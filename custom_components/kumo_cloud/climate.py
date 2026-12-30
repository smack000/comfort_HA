"""Platform for Kumo Cloud climate integration.

Merged from multiple forks:
- ekiczek: Mitsubishi proprietary F/C temperature lookup tables (PR #23, PR #199)
- tw3rp: Improved entity availability
- Fan/vane UI mapping: Correct Comfort app labels for fan speeds and vane positions
"""

from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import KumoCloudDataUpdateCoordinator, KumoCloudDevice, _VersionedLogger
from .entity import KumoCloudEntity
from .settle import mode_on_its_way
from .temperature import c_to_f, f_to_c
from .last_hvac_mode import recall as recall_last_hvac_mode
from .last_hvac_mode import remember as remember_last_hvac_mode
from .const import (
    DOMAIN,
    OPERATION_MODE_OFF,
    OPERATION_MODE_COOL,
    OPERATION_MODE_HEAT,
    OPERATION_MODE_DRY,
    OPERATION_MODE_VENT,
    OPERATION_MODE_AUTO,
    OPERATION_MODE_AUTO_COOL,
    OPERATION_MODE_AUTO_HEAT,
)

_LOGGER = _VersionedLogger(logging.getLogger(__name__))


# Sent along with a mode or the other setpoint so the cloud keeps them. Passed
# as keys to preserve: their values are read when the request is built, from
# what the cloud accepted, never from a command it may still refuse.
SETPOINT_KEYS = frozenset({"spCool", "spHeat"})


def _hvac_mode_of(record: dict[str, Any]) -> HVACMode | None:
    """The HVAC mode a record shows (unknown modes as None, power 0 as off)."""
    if record.get("power", 0) == 0:
        return HVACMode.OFF
    return KUMO_TO_HVAC_MODE.get(record.get("operationMode", OPERATION_MODE_OFF))


def _round_temp_for_kumo(temp: float) -> float:
    """Round a temperature to the nearest 0.5°C boundary.

    Kumo Cloud stores and accepts all setpoints at 0.5°C precision; values that
    don't land on a 0.5°C boundary get silently rounded by the cloud API.  We
    round explicitly on the way out so that the value we cache locally always
    matches what the cloud will actually store.
    """
    return round(temp * 2) / 2


# =============================================================================
# Fan speed mapping: Kumo Cloud API values <-> Comfort app UI labels
# =============================================================================
# The V3 API uses internal speed names that don't match what the Comfort app
# or physical remote displays. This mapping translates between the two.

API_TO_UI_FAN = {
    "auto": "auto",
    "superQuiet": "quiet",       # vendor "superQuiet"    -> UI "quiet"
    "quiet": "low",              # vendor "quiet"         -> UI "low"
    "low": "medium",             # vendor "low"           -> UI "medium"
    "powerful": "high",          # vendor "powerful"      -> UI "high"
    "superPowerful": "powerful", # vendor "superPowerful" -> UI "powerful"
}
UI_TO_API_FAN = {
    "auto": "auto",
    "quiet": "superQuiet",
    "low": "quiet",
    "medium": "low",
    "high": "powerful",
    "powerful": "superPowerful",
}
# Order matters for HomeKit bucketing; keep low->high progression
UI_FAN_ORDER = ["auto", "quiet", "low", "medium", "high", "powerful"]


# =============================================================================
# Vane (air direction) mapping: Kumo Cloud API values <-> Comfort app UI labels
# =============================================================================

API_TO_UI_VANE = {
    "auto": "auto",
    "swing": "swing",
    "vertical": "lowest",
    "midvertical": "low",
    "midpoint": "middle",
    "midhorizontal": "high",
    "horizontal": "highest",
}
UI_TO_API_VANE = {
    "auto": "auto",
    "swing": "swing",
    "lowest": "vertical",
    "low": "midvertical",
    "middle": "midpoint",
    "high": "midhorizontal",
    "highest": "horizontal",
}
UI_VANE_ORDER = ["auto", "swing", "lowest", "low", "middle", "high", "highest"]


# Mapping from Kumo Cloud operation modes to Home Assistant HVAC modes
KUMO_TO_HVAC_MODE = {
    OPERATION_MODE_OFF: HVACMode.OFF,
    OPERATION_MODE_COOL: HVACMode.COOL,
    OPERATION_MODE_HEAT: HVACMode.HEAT,
    OPERATION_MODE_DRY: HVACMode.DRY,
    OPERATION_MODE_VENT: HVACMode.FAN_ONLY,
    OPERATION_MODE_AUTO: HVACMode.HEAT_COOL,
    OPERATION_MODE_AUTO_COOL: HVACMode.HEAT_COOL,
    OPERATION_MODE_AUTO_HEAT: HVACMode.HEAT_COOL,
}

# Reverse mapping
HVAC_TO_KUMO_MODE = {
    HVACMode.OFF: OPERATION_MODE_OFF,
    HVACMode.COOL: OPERATION_MODE_COOL,
    HVACMode.HEAT: OPERATION_MODE_HEAT,
    HVACMode.DRY: OPERATION_MODE_DRY,
    HVACMode.FAN_ONLY: OPERATION_MODE_VENT,
    HVACMode.HEAT_COOL: OPERATION_MODE_AUTO,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kumo Cloud climate devices."""
    coordinator: KumoCloudDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities = []
    for zone in coordinator.zones:
        if "adapter" in zone and zone["adapter"]:
            device_serial = zone["adapter"]["deviceSerial"]
            zone_id = zone["id"]

            device = KumoCloudDevice(coordinator, zone_id, device_serial)
            entities.append(KumoCloudClimate(device))

    async_add_entities(entities)


class KumoCloudClimate(KumoCloudEntity, ClimateEntity):
    """Representation of a Kumo Cloud climate device."""

    _attr_name = None

    def __init__(self, device: KumoCloudDevice) -> None:
        """Initialize the climate device."""
        super().__init__(device)
        self._attr_unique_id = device.unique_id

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Return supported features based on the device profile.

        Read from the current profile on every access. This used to be
        computed once in __init__, so a profile fetch that failed on the first
        poll left the entity without fan, swing and target-range support until
        the next restart.
        """
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_OFF
            | ClimateEntityFeature.TURN_ON
        )

        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile

            # Check for fan speed support
            if profile_data.get("numberOfFanSpeeds", 0) > 0:
                features |= ClimateEntityFeature.FAN_MODE

            # Check for vane/swing support
            if profile_data.get("hasVaneSwing", False):
                features |= ClimateEntityFeature.SWING_MODE
            if profile_data.get("hasVaneDir", False):
                features |= ClimateEntityFeature.SWING_MODE

            # Check if device supports both heat and cool (for dual setpoint support)
            if profile_data.get("hasModeHeat", False):
                features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE

        return features

    # ---- Temperature properties ---------------------------------------------

    # Home Assistant 2026.11 renamed the climate temperature members to
    # native_* (temperature_unit -> native_temperature_unit, and so on) and
    # stops serving the old names in 2027.11. The properties below carry the
    # new names; the old names are added at the end of the class when the
    # installed Home Assistant predates the rename.

    @property
    def native_temperature_unit(self) -> str:
        """Return the unit of measurement matching the HA configuration.

        When HA is configured for Fahrenheit we report in Fahrenheit and use
        Mitsubishi's proprietary lookup tables for the conversion; otherwise
        we report raw Celsius from the API.
        """
        return self.hass.config.units.temperature_unit

    def _kumo_to_ha(self, celsius: float | None) -> float | None:
        """Convert a Kumo Cloud Celsius value to the HA display unit."""
        if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return c_to_f(celsius)
        return celsius

    def _ha_to_kumo(self, temp: float) -> float:
        """Convert an HA temperature value to Kumo Cloud Celsius."""
        if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return f_to_c(temp)
        return _round_temp_for_kumo(temp)

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature."""
        return self._kumo_to_ha(self.device.device_data.get("roomTemp"))

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature for single-setpoint modes."""
        device_data = self.device.device_data
        hvac_mode = self.hvac_mode

        if hvac_mode == HVACMode.COOL:
            return self._kumo_to_ha(device_data.get("spCool"))
        elif hvac_mode == HVACMode.HEAT:
            return self._kumo_to_ha(device_data.get("spHeat"))

        # HEAT_COOL uses target_temperature_high/low instead
        return None

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return the upper bound temperature for heat/cool mode."""
        if self.hvac_mode == HVACMode.HEAT_COOL:
            return self._kumo_to_ha(self.device.device_data.get("spCool"))
        return None

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return the lower bound temperature for heat/cool mode."""
        if self.hvac_mode == HVACMode.HEAT_COOL:
            return self._kumo_to_ha(self.device.device_data.get("spHeat"))
        return None

    @property
    def min_temp(self) -> float:
        """Return minimum temperature."""
        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile
            min_setpoints = profile_data.get("minimumSetPoints", {})
            min_c = min(min_setpoints.get("heat", 16), min_setpoints.get("cool", 16))
        else:
            min_c = 16.0
        return self._kumo_to_ha(min_c)

    @property
    def max_temp(self) -> float:
        """Return maximum temperature."""
        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile
            max_setpoints = profile_data.get("maximumSetPoints", {})
            max_c = max(max_setpoints.get("heat", 30), max_setpoints.get("cool", 30))
        else:
            max_c = 30.0
        return self._kumo_to_ha(max_c)

    @property
    def target_temperature_step(self) -> float:
        """Return the supported step of target temperature.

        The cloud API stores setpoints in Celsius at 0.5°C precision, so the
        Celsius step is 0.5.  When the UI is in Fahrenheit the step must be 1°F
        because 0.5°C ≈ 0.9°F — there is no Fahrenheit increment that maps
        cleanly to a sub-integer Celsius value, so integer degrees are the
        minimum meaningful precision in Fahrenheit.
        """
        if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return 1.0
        return 0.5

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return current HVAC mode.

        A mode this integration does not know is reported as unknown (None),
        not as `off`: `off` is a real state that automations act on, and the
        unit is powered on.
        """
        return _hvac_mode_of(self.device.device_data)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return the list of available HVAC modes."""
        modes = [HVACMode.OFF]

        profile = self.device.profile_data
        if profile:
            profile_data = profile[0] if isinstance(profile, list) else profile
            max_setpoints = profile_data.get("maximumSetPoints", {})

            # Add modes based on device capabilities; fall back to
            # maximumSetPoints keys when the has-mode flags are absent.
            if profile_data.get("hasModeHeat", False) or "heat" in max_setpoints:
                modes.append(HVACMode.HEAT)
            if profile_data.get("hasModeCool", False) or "cool" in max_setpoints:
                modes.append(HVACMode.COOL)
            if profile_data.get("hasModeDry", False):
                modes.append(HVACMode.DRY)
            if profile_data.get("hasModeFan", False) or profile_data.get("hasModeVent", False):
                modes.append(HVACMode.FAN_ONLY)
            if profile_data.get("hasModeAuto", False) or "auto" in max_setpoints:
                modes.append(HVACMode.HEAT_COOL)
        else:
            modes.extend([HVACMode.HEAT, HVACMode.COOL])

        return modes

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return current HVAC action based on actual device status."""
        hvac_mode = self.hvac_mode
        if hvac_mode is None:
            return None
        if hvac_mode == HVACMode.OFF:
            return HVACAction.OFF

        device_data = self.device.device_data
        operation_mode = device_data.get("operationMode", OPERATION_MODE_OFF)
        power = device_data.get("power", 0)

        if operation_mode == OPERATION_MODE_OFF or power == 0:
            return HVACAction.OFF

        # If device is on and has a valid operation mode, show it as active
        if operation_mode == OPERATION_MODE_HEAT:
            # For heating mode, show as heating if power is on
            return HVACAction.HEATING
        elif operation_mode == OPERATION_MODE_COOL:
            # For cooling mode, show as cooling if power is on
            return HVACAction.COOLING
        elif operation_mode == OPERATION_MODE_DRY:
            return HVACAction.DRYING
        elif operation_mode == OPERATION_MODE_VENT:
            return HVACAction.FAN
        elif operation_mode in (
            OPERATION_MODE_AUTO,
            OPERATION_MODE_AUTO_COOL,
            OPERATION_MODE_AUTO_HEAT,
        ):
            # For auto mode, determine action based on current vs target temperature.
            # Dead-band is 0.5°C / 1°F — scale to whichever unit we're reporting in.
            dead_band = 1.0 if self.native_temperature_unit == UnitOfTemperature.FAHRENHEIT else 0.5
            current_temp = self.native_current_temperature

            if current_temp is not None:
                # For autoCool/autoHeat, use the specific mode's action
                if operation_mode == OPERATION_MODE_AUTO_COOL:
                    target_temp = self.native_target_temperature_high
                    if target_temp is not None and current_temp > target_temp + dead_band:
                        return HVACAction.COOLING
                elif operation_mode == OPERATION_MODE_AUTO_HEAT:
                    target_temp = self.native_target_temperature_low
                    if target_temp is not None and current_temp < target_temp - dead_band:
                        return HVACAction.HEATING
                else:
                    # For generic auto mode, check both setpoints
                    high_temp = self.native_target_temperature_high
                    low_temp = self.native_target_temperature_low

                    if high_temp is not None and current_temp > high_temp + dead_band:
                        return HVACAction.COOLING
                    elif low_temp is not None and current_temp < low_temp - dead_band:
                        return HVACAction.HEATING

            # Default to idle for auto mode if we can't determine
            return HVACAction.IDLE

        # If power is on but we can't determine the action, show as idle
        return HVACAction.IDLE

    # ---- Fan mode -----------------------------------------------------------

    @property
    def fan_mode(self) -> str | None:
        """Return current fan mode (canonical lowercase UI label)."""
        fan_speed = self.device.device_data.get("fanSpeed")
        return API_TO_UI_FAN.get(fan_speed, fan_speed)

    @property
    def fan_modes(self) -> list[str]:
        """Return the list of available fan modes."""
        return UI_FAN_ORDER.copy()

    # ---- Swing (vane) mode --------------------------------------------------

    @property
    def swing_mode(self) -> str | None:
        """Return current vane position (canonical lowercase UI label)."""
        swing = self.device.device_data.get("airDirection")
        return API_TO_UI_VANE.get(swing, swing)

    @property
    def swing_modes(self) -> list[str] | None:
        """Return the list of available swing modes."""
        profile = self.device.profile_data
        if not profile:
            return None

        profile_data = profile[0] if isinstance(profile, list) else profile
        if not (profile_data.get("hasVaneDir", False) or profile_data.get("hasVaneSwing", False)):
            return None

        return UI_VANE_ORDER.copy()

    # ---- Misc properties ----------------------------------------------------

    @property
    def current_humidity(self) -> float | None:
        """The room humidity: the device record's, else the adapter's.

        The standard climate attribute (current_humidity). It replaces the
        custom `humidity` attribute this entity used to add.
        """
        device_data = self.device.device_data
        if "humidity" in device_data:
            return device_data["humidity"]
        return self.device.zone_data.get("adapter", {}).get("humidity")

    @property
    def available(self) -> bool:
        """Return True if entity is available.

        Keep entity available when we have data even if the last poll failed.
        This prevents automations from triggering spuriously when the entity
        flickers between available/unavailable due to transient API errors.
        """
        has_data = (
            self.device.zone_data
            and self.device.device_data
            and self.coordinator.data is not None
        )
        return bool(has_data) and self.device.available

    async def _send(
        self, commands: dict[str, Any], preserve: frozenset[str] = frozenset()
    ) -> None:
        """Send a command. The coordinator shows it at once, on every entity."""
        _LOGGER.debug(
            "send for %s: commands=%s, preserve=%s",
            self.device.device_serial, commands, sorted(preserve),
        )
        await self.device.send_command(commands, preserve)

    def _setpoint(self, value: float, mode: str) -> float:
        """An HA setpoint as Kumo Celsius, refused if outside its mode's limits.

        min_temp/max_temp span every mode, so HA's own check lets through, say,
        52 F in cool, where the unit's lowest cool setpoint is 61 F (16 C).
        mode is "cool" for spCool and "heat" for spHeat, in heat_cool too: the
        profile's "auto" minimum (16 C) is above the 15.5 C (60 F) spHeat that
        Austin's units take in heat_cool.
        """
        if not math.isfinite(value):
            raise ServiceValidationError(f"Temperature {value} is not a number")
        celsius = self._ha_to_kumo(value)
        profile = self.device.profile_data
        profile_data = (profile[0] if isinstance(profile, list) else profile) if profile else {}
        mins = profile_data.get("minimumSetPoints", {})
        maxs = profile_data.get("maximumSetPoints", {})
        low = mins.get(mode, 16.0)
        high = maxs.get(mode, 30.0)
        if not low <= celsius <= high:
            raise ServiceValidationError(
                f"{value} is outside the {self.device.name} {mode} range "
                f"{self._kumo_to_ha(low)} to {self._kumo_to_ha(high)}"
            )
        return celsius

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target HVAC mode."""
        if hvac_mode == HVACMode.OFF:
            await self._send({"operationMode": OPERATION_MODE_OFF})
        else:
            kumo_mode = HVAC_TO_KUMO_MODE.get(hvac_mode)
            if kumo_mode:
                await self._send({"operationMode": kumo_mode}, SETPOINT_KEYS)
                # Only a mode set through HA, once accepted: turn_on restores it.
                remember_last_hvac_mode(self.hass, self.unique_id, hvac_mode)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature.

        Honors an optional ``hvac_mode`` kwarg (per HA's climate.set_temperature
        spec): when supplied, the mode switch is folded into the same command
        batch as the setpoints so a caller can e.g. move a unit from ``cool`` to
        ``heat_cool`` and set a 60/80 range in a single service call.
        """
        commands = {}
        preserve: frozenset[str] = frozenset()

        device_data = self.device.device_data

        # If a mode was requested, queue the operationMode change and treat that
        # mode as the effective mode for interpreting the setpoint kwargs below.
        # One batch with the setpoints, instead of a second, rate-limited send.
        # Left out only when the unit reports that mode, the mode the cloud accepted and
        # the mode shown are both it too, and no mode command is undecided: one still
        # out may be refused, one waiting may be dropped with its cancelled caller, and
        # this call must then carry the mode itself.
        requested_mode = kwargs.get(ATTR_HVAC_MODE)
        reported = self.coordinator.devices.get(self.device.device_serial, {})
        if requested_mode is not None and not (
            requested_mode == _hvac_mode_of(self.device.accepted_data) == self.hvac_mode
            and requested_mode == _hvac_mode_of(reported)
            and not mode_on_its_way(reported)
            and "operationMode" not in self.device.undecided_keys
        ):
            kumo_mode = HVAC_TO_KUMO_MODE.get(requested_mode)
            if kumo_mode:
                commands["operationMode"] = kumo_mode
        hvac_mode = requested_mode if requested_mode is not None else self.hvac_mode
        # Without one, the setpoints are meant for the mode shown. The coordinator sends
        # that along where the unit is not in it.

        _LOGGER.debug(
            "async_set_temperature for %s: kwargs=%s, effective hvac_mode=%s, device_data spHeat=%s spCool=%s",
            self.device.device_serial, kwargs, hvac_mode,
            device_data.get("spHeat"), device_data.get("spCool"),
        )

        if hvac_mode == HVACMode.HEAT_COOL:
            # Handle dual setpoint mode
            target_temp_high = kwargs.get(ATTR_TARGET_TEMP_HIGH)
            target_temp_low = kwargs.get(ATTR_TARGET_TEMP_LOW)

            if kwargs.get(ATTR_TEMPERATURE) is not None and (
                target_temp_high is None and target_temp_low is None
            ):
                raise ServiceValidationError(
                    "heat_cool takes target_temp_low and target_temp_high, not temperature"
                )

            # A side not given keeps its existing setpoint.
            preserve = SETPOINT_KEYS
            if target_temp_high is not None:
                commands["spCool"] = self._setpoint(target_temp_high, "cool")
            if target_temp_low is not None:
                commands["spHeat"] = self._setpoint(target_temp_low, "heat")
            # Home Assistant checks low against high only when both are given. One side
            # alone is checked here against the other side shown, which it keeps; the
            # coordinator checks the value it keeps once more before the request goes.
            # A switch to heat_cool with neither side goes with the pair the unit has.
            heat = commands.get("spHeat", device_data.get("spHeat"))
            cool = commands.get("spCool", device_data.get("spCool"))
            if (
                (target_temp_high is not None or target_temp_low is not None)
                and isinstance(heat, (int, float)) and isinstance(cool, (int, float))
                and heat >= cool
            ):
                raise ServiceValidationError(
                    f"In heat_cool the low setpoint ({self._kumo_to_ha(heat)}) must be "
                    f"below the high one ({self._kumo_to_ha(cool)})"
                )
        else:
            # Handle single setpoint modes
            target_temp = kwargs.get(ATTR_TEMPERATURE)

            # Refuse - rather than drop - a setpoint the effective mode cannot
            # use, so the call fails instead of reporting success.
            if target_temp is None and (
                kwargs.get(ATTR_TARGET_TEMP_LOW) is not None
                or kwargs.get(ATTR_TARGET_TEMP_HIGH) is not None
            ):
                raise ServiceValidationError(
                    f"A temperature range needs heat_cool; the mode is {hvac_mode}. "
                    "Pass hvac_mode: heat_cool to set a range."
                )
            if target_temp is not None and hvac_mode not in (HVACMode.COOL, HVACMode.HEAT):
                raise ServiceValidationError(
                    f"A temperature can be set in heat or cool; the mode is {hvac_mode}"
                )

            if target_temp is not None or "operationMode" in commands:
                # Carry the existing setpoints along so the cloud doesn't reset
                # them: the other one, or both for a bare mode switch (no
                # temperature supplied), mirroring async_set_hvac_mode.
                preserve = SETPOINT_KEYS
            if target_temp is not None:
                if hvac_mode == HVACMode.COOL:
                    commands["spCool"] = self._setpoint(target_temp, "cool")
                else:
                    commands["spHeat"] = self._setpoint(target_temp, "heat")

        preserve -= commands.keys()
        if commands or preserve:
            await self._send(commands, preserve)
        if requested_mode is not None:
            # Asked for through HA and the call did not fail: turn_on restores
            # it, also when it was already the unit's mode.
            remember_last_hvac_mode(self.hass, self.unique_id, requested_mode)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set new target fan mode (accepts UI label, sends API value)."""
        api_value = UI_TO_API_FAN.get(fan_mode.lower(), fan_mode)
        _LOGGER.debug("Setting fan mode: UI '%s' -> API '%s'", fan_mode, api_value)
        await self._send({"fanSpeed": api_value})

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set vane position (accepts UI label, sends API value)."""
        api_value = UI_TO_API_VANE.get(swing_mode.lower(), swing_mode)
        _LOGGER.debug("Setting swing mode: UI '%s' -> API '%s'", swing_mode, api_value)
        await self._send({"airDirection": api_value})

    async def async_turn_on(self) -> None:
        """Turn the entity on.

        A unit that is off goes back to the last mode set through Home
        Assistant, if it is still one of its modes. Otherwise, and always for a
        unit that is running (its mode may have been set from the Comfort app
        or a wall controller since), the reported mode is sent, or cool.
        """
        # The mode shown, a mode command not yet accepted included: sending the
        # accepted mode would undo that command if the cloud then took it. If
        # it is refused instead, this sends its mode once more. The setpoints
        # are read when the request is built, from what the cloud accepted.
        device_data = self.device.device_data
        operation_mode = device_data.get("operationMode", OPERATION_MODE_COOL)

        remembered = None
        if (
            device_data.get("power") == 0
            # A unit turned off here that a late command turned on again shows as off.
            or operation_mode == OPERATION_MODE_OFF
        ):
            remembered = recall_last_hvac_mode(self.hass, self.unique_id, self.hvac_modes)
            if remembered is None and self.device.meant_off:
                # Such an off came right behind a heat_cool command.
                remembered = HVACMode.HEAT_COOL
        if remembered is not None:
            operation_mode = HVAC_TO_KUMO_MODE[remembered]
        elif operation_mode in (OPERATION_MODE_AUTO_COOL, OPERATION_MODE_AUTO_HEAT):
            # autoCool / autoHeat are what the cloud REPORTS while a unit in
            # auto is cooling or heating. The mode to command is "auto".
            operation_mode = OPERATION_MODE_AUTO
        elif operation_mode not in HVAC_TO_KUMO_MODE.values() or (
            operation_mode == OPERATION_MODE_OFF
        ):
            operation_mode = OPERATION_MODE_COOL

        await self._send({"operationMode": operation_mode}, SETPOINT_KEYS)

    async def async_turn_off(self) -> None:
        """Turn the entity off."""
        await self._send({"operationMode": OPERATION_MODE_OFF})

    # Home Assistant before 2026.11 reads the old member names.
    if not hasattr(ClimateEntity, "native_temperature_unit"):
        temperature_unit = native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature
        target_temperature_high = native_target_temperature_high
        target_temperature_low = native_target_temperature_low
