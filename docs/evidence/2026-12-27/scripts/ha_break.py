"""Try to break the integration's hold and settle check, through Home Assistant.

Every earlier run sent to the cloud itself. This one calls Home Assistant's climate
services, as the card and automations do, and watches the units from a separate cloud
login (GET every 5 s). It reuses kumo_lab.py: guards off/on with read-back, the
failsafe automation, the redacted log, the preflight and the final checks.

    ... | python ha_break.py OUT [--apply] [--minutes 230] [--only NAME,NAME]

Scored on the cloud record (adapter report newer than the last send), not on what
Home Assistant shows:
  ok        on target at +165 s after Home Assistant's last send, and stays there
  repaired  off target at +165 s, put right by the settle check
  WRONG     neither
"""
import argparse
import asyncio
import datetime
import json
import random
import sys

import kumo_lab as L

F = {**L.F_TO_C, 60: 15.5}
PAIRS = ((64, 75), (62, 77), (60, 80), (61, 78), (63, 76))   # F; no unit heats or cools
# For a cold room: heat stays at the 60 F the house is kept at anyway.
COLD = ((60, 75), (60, 77), (60, 80), (60, 78), (60, 76))
# name -> trials per unit
PLAN = {"pair5": 2, "pair20": 3, "pair45": 3, "pair65": 2, "slider": 2, "chain3": 2, "spam": 1,
        "undo": 1, "cool_in_hold": 1, "cool_return": 3, "card_return": 2, "off_in_hold": 1,
        "fan_in_hold": 1, "app_mode_in_hold": 1, "app_set_in_hold": 1, "app_set_after": 1,
        "range_with_mode": 1}
# The second round: off and mode commands close behind a heat_cool one, after the first
# round saw a unit turn itself back on 40 s after an off.
PLAN_OFF = {"off15": 2, "off30": 2, "off50": 2, "off75": 1, "off_pair": 3, "off_in_hold": 2,
            "off_on_fast": 2, "off_range": 2, "off_twice": 1, "cool_off": 1, "off_fan": 1,
            "cool_after": 2, "heat_after": 1, "cool_in_hold": 1}
# The third round (2026-12-22): the same cases mixed, to see what Home Assistant shows
# (shown.py reads its history afterwards), and a bare return to heat_cool from cool.
PLAN_SHOW = {"pair5": 1, "pair20": 2, "pair45": 2, "slider": 2, "chain3": 1, "spam": 1, "undo": 1,
             "cool_return": 2, "card_return": 1, "bare_return": 2, "app_set_after": 1,
             "off15": 2, "off50": 2, "off_in_hold": 1, "off_on_fast": 2, "off_range": 1,
             "cool_after": 1}
# The fourth: what the reviewers asked for, and the return to heat_cool that ended in cool.
PLAN_ASKED = {"off_on_fast": 6, "off_on60": 2, "off_long": 3, "bare60": 2, "recent_keep": 1,
              "app_recent": 1, "pair20": 1, "slider": 1, "chain3": 1, "off50": 1, "card_return": 1,
              "cool_after": 1, "app_set_after": 1}
PLAN_AGAIN = {"off_on_fast": 4, "recent_keep": 2, "app_off1": 1, "app_off5": 1, "app_off15": 1,
              "cool_off_cool": 3, "cool_off_off": 1}
# The fifth (2026-12-25): every mode command is checked now, and a range for a unit that
# fell out of heat_cool looks at the unit first.
PLAN_CHECKED = {"modes": 1, "app_switch": 1, "off_on_range": 3, "app_off_range5": 1,
                "app_off_range30": 1, "app_off_range90": 1, "app_cool_temp10": 1,
                "app_cool_temp70": 1, "app_cool_temp110": 1, "app_cool_same": 1,
                "cool_at110": 1, "dry_at110": 1, "ranges": 2, "fan_late": 1}
# The sixth, same day: dry did not stay in 3 of 3 trials of the fifth.
PLAN_TURNON = {"on_range1": 1, "on_range3": 2, "on_range5": 2, "on_range8": 1, "late_on_range3": 1,
               "late_on_range5": 1, "on_fan3": 1, "app_off_range5": 1, "off_on_fast": 1,
               "app_off_cool": 2, "on_fan_off": 1}
PLAN_DRY = {"dry_long": 1, "dry_twice": 1, "dry_after_off": 1, "dry_after_fan": 1, "fan_long": 1,
            "cool_long": 1}
# The seventh (2026-12-26), on the last build before the release: heat_cool asked for here after
# cool in the app, and a fan change in the same moment as a range.
PLAN_FINAL = {"app_cool_back5": 2, "app_cool_back60": 1, "fan_range": 2, "on_fan_range4": 1,
              "off_on_range": 2, "on_range3": 1, "on_range5": 1, "on_fan3": 1, "app_off_range5": 1,
              "app_cool_same": 1, "app_off_cool": 1, "slider": 1, "pair20": 1, "cool_return": 1,
              "fan_in_hold": 1}
# The eighth, same day: is a setpoint change close to a fan change lost? Nothing else was sent to
# the unit for 130 s before each trial. range_only is the comparison.
PLAN_FAN = {"fan5_range": 5, "fan15_range": 3, "fan30_range": 2, "range_fan5": 3, "range_fan25": 2,
            "range_only": 3}
# The ninth, same day, on a test build where a service makes the next command to a unit wait as
# after a 429 (10 s) or for a new token. The app changes the mode during that wait.
PLAN_WAIT = {"wait_rate": 1, "wait_token": 1, "wait_same_cool": 3, "wait_off": 2, "wait_cool": 1,
             "wait_fan_cool": 2, "wait_mode_added_off": 1}
# The tenth: the first of these was often still held when the app changed the mode. 110 s after
# the turn-on nothing holds it any more, and the check on the turn-on still runs.
PLAN_WAIT2 = {"wait2_same_cool": 3, "wait2_mode_added_off": 2, "wait2_mode_added": 1}
# The eleventh: the second of those found a unit turned back on after an off in the app that no read
# or push had shown yet. The same with the off 5, 3 and 1 s before the range goes out, without
# cool first, and with a mode from here just after the off.
PLAN_WAIT3 = {"wait3_off5": 2, "wait3_off3": 3, "wait3_off1": 1, "wait3_plain3": 2, "app_off_heat2": 1,
              "wait2_same_cool": 1}
# The twelfth: the seventh again on the build with the fixes from those, and heat_cool followed at
# once by a range that names it too.
PLAN_FINAL2 = {**PLAN_FINAL, "named_pair1": 2}
# The thirteenth (2026-12-27), on a test build with the fix for the off the eleventh found: a request
# that waited reads the unit before it turns it on. Also with a mode asked for here, and with
# nothing changed meanwhile: then it must still go out.
PLAN_WAIT4 = {"wait3_off5": 1, "wait3_off3": 3, "wait3_off1": 1, "wait4_mode_off3": 2,
              "wait4_mode_off1": 1, "wait4_mode": 1, "wait4_on": 1, "wait2_mode_added": 1}
LOST_AT, REPAIR_WAIT = 165, 420


def steps(name, x, y, z, fan):
    """[(second, what, value)], and the expected end: a pair in heat_cool, or a mode."""
    if name[3:].isdigit() and name.startswith("off"):
        return [(0, "set", x), (int(name[3:]), "mode", "off")], "off"
    if name.startswith("app_off_range"):    # and a range from here after it: still off
        at = 60 + int(name[13:])
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None),
                (at, "app", {"operationMode": "off"}), (at + 10, "set", y)], "off"
    if name.startswith("on_range"):         # the unit's next report can still say off
        return [(0, "set", x), (20, "mode", "off"), (30, "on", None),
                (30 + int(name[8:]), "set", y)], y
    if name.startswith("late_on_range"):    # with no heat_cool command near the off
        return [(0, "mode", "off"), (130, "on", None), (130 + int(name[13:]), "set", y)], y
    if name.startswith("on_fan") and name[6:].isdigit():
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None),
                (60 + int(name[6:]), "fan", "low"), (100, "fan", fan)], x
    if name == "app_off_cool":      # off in the app before the unit reported on, then cool there
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None),
                (62.5, "app", {"operationMode": "off"}), (125, "app", {"operationMode": "cool"})], "cool"
    if name == "on_fan_off":        # an off behind a fan call that may be refused
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None), (62, "fan", fan),
                (64, "mode", "off")], "off"
    if name.startswith("app_cool_temp"):    # cool in the app, then its setpoint from here
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None),
                (120, "app", {"operationMode": "cool", "spCool": F[y[1]]}),
                (120 + int(name[13:]), "temp", z[1])], "cool"
    if name.endswith("_range") and name[3:-6].isdigit():    # fan first, then the range
        return [(0, "fan", fan), (int(name[3:-6]), "set", x)], x
    if name.startswith("range_fan"):
        return [(0, "set", x), (int(name[9:]), "fan", fan)], x
    if name == "range_only":
        return [(0, "set", x)], x
    if name in ("wait_rate", "wait_token"):
        return [(0, "set", x), (124, "arm", name[5:]), (125, "set", y)], y
    turned_on = [(0, "set", x), (20, "mode", "off"), (60, "on", None)]
    if name == "wait2_same_cool":
        return [*turned_on, (171, "arm", "rate"), (172, "set", y),
                (176, "app", {"operationMode": "cool"})], y
    if name == "wait2_mode_added":
        return [*turned_on, (160, "app", {"operationMode": "cool"}), (171, "arm", "rate"),
                (172, "set", y)], y
    if name == "wait2_mode_added_off":
        return [*turned_on, (160, "app", {"operationMode": "cool"}), (171, "arm", "rate"),
                (172, "set", y), (177, "app", {"operationMode": "off"})], "off"
    if name.startswith("wait3_off"):
        return [*turned_on, (160, "app", {"operationMode": "cool"}), (171, "arm", "rate"),
                (172, "set", y), (182 - int(name[9:]), "app", {"operationMode": "off"})], "off"
    if name.startswith("wait3_plain"):
        return [*turned_on, (171, "arm", "rate"), (172, "set", y),
                (182 - int(name[11:]), "app", {"operationMode": "off"})], "off"
    if name.startswith("wait4_mode"):   # heat_cool asked for in cool; off in the app N s before it goes
        return [(0, "set", x), (20, "mode", "cool"), (164, "arm", "rate"), (165, "mode", "heat_cool"),
                *([(175 - int(name[14:]), "app", {"operationMode": "off"})] if name[10:] else [])
                ], "off" if name[10:] else x
    if name == "wait4_on":          # off all along: a turn-on that waited still goes out
        return [(0, "set", x), (20, "mode", "off"), (149, "arm", "rate"), (150, "on", None)], x
    if name == "named_pair1":
        return [(0, "set", x), (20, "mode", "off"), (60, "mode", "heat_cool"), (61, "range", y)], y
    if name == "app_off_heat2":     # who is newer? The call from here
        return [*turned_on, (170, "app", {"operationMode": "off"}), (172, "mode", "cool")], "cool"
    if name == "wait_same_cool":    # looks like a unit that left heat_cool by itself
        return [*turned_on, (104, "arm", "rate"), (105, "set", y),
                (110, "app", {"operationMode": "cool"})], y
    if name == "wait_off":
        return [*turned_on, (104, "arm", "rate"), (105, "set", y),
                (110, "app", {"operationMode": "off"})], "off"
    if name == "wait_cool":         # on another setpoint: someone's choice
        return [*turned_on, (104, "arm", "rate"), (105, "set", y),
                (110, "app", {"operationMode": "cool", "spCool": F[z[1]]})], "cool"
    if name == "wait_fan_cool":     # the fan change shares the request and still goes
        return [*turned_on, (105, "fan", "low"), (105.4, "arm", "rate"), (105.5, "fan", "medium"),
                (105.5, "set", y),
                (115, "app", {"operationMode": "cool", "spCool": F[z[1]]})], "cool"
    if name == "wait_mode_added_off":   # heat_cool was added to the range, then an off
        return [*turned_on, (100, "app", {"operationMode": "cool"}), (108, "arm", "rate"),
                (109, "set", y), (114, "app", {"operationMode": "off"})], "off"
    if name.startswith("app_cool_back"):    # cool in the app, then heat_cool again from here
        at = 60 + int(name[13:])
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None),
                (at, "app", {"operationMode": "cool"}), (at + 33, "mode", "heat_cool")], x
    if name.startswith("on_fan_range"):     # both at once, just after a turn-on
        at = 60 + int(name[12:])
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None), (at, "fan", "low"),
                (at, "set", y), (100, "fan", fan)], y
    if name.startswith("app_off"):  # turned on here, off in the app N s later: stays off
        return [(0, "set", x), (20, "mode", "off"), (60, "on", None),
                (60 + int(name[7:]), "app", {"operationMode": "off"})], "off"
    if name.startswith("pair"):
        return [(0, "set", x), (int(name[4:]), "set", y)], y
    return {
        "slider": ([(0, "set", x), (1.2, "set", (x[0], y[1])), (2.5, "set", y),
                    (3.9, "set", (y[0], z[1])), (5, "set", z)], z),
        "chain3": ([(0, "set", x), (20, "set", y), (90, "set", z)], z),
        "spam": ([(6 * i, "set", (x, y)[i % 2]) for i in range(10)] + [(62, "set", z)], z),
        "undo": ([(0, "set", x), (20, "set", y), (40, "set", x)], x),
        "cool_in_hold": ([(0, "set", x), (15, "set", y), (30, "mode", "cool"),
                          (100, "mode", "heat_cool")], y),
        "cool_return": ([(0, "mode", "cool"), (10, "temp", 76), (75, "range", x)], x),
        "card_return": ([(0, "mode", "cool"), (10, "temp", 76), (75, "mode", "heat_cool"),
                         (80, "set", x)], x),
        # An older value brought back after a long off: does it ever stay?
        "off_long": ([(0, "set", x), (30, "mode", "off"), (270, "range", x)], x),
        "off_on60": ([(0, "set", x), (20, "mode", "off"), (80, "on", None)], x),
        "bare60": ([(0, "set", x), (20, "mode", "cool"), (30, "temp", 77),
                    (90, "mode", "heat_cool")], (x[0], 77)),
        # The app brings back a cool setpoint from two changes ago; a call that keeps the
        # setpoints must send the ones shown.
        "recent_keep": ([(0, "set", y), (190, "set", z), (380, "set", x),
                         (420, "app", {"spCool": F[y[1]]}), (445, "mode", "heat_cool")], x),
        "app_recent": ([(0, "set", y), (190, "set", z), (380, "set", x),
                        (400, "app", {"spCool": F[y[1]]})], (x[0], y[1])),
        "bare_return": ([(0, "set", x), (20, "mode", "cool"), (30, "temp", 76),
                         (170, "mode", "heat_cool")], (x[0], 76)),
        "off_in_hold": ([(0, "set", x), (15, "set", y), (25, "mode", "off"), (90, "on", None)], y),
        "fan_in_hold": ([(0, "set", x), (15, "set", y), (25, "fan", "low"), (45, "fan", fan)], y),
        "app_mode_in_hold": ([(0, "set", x), (15, "set", y),
                              (35, "app", {"operationMode": "cool"})], "cool"),
        "off_pair": ([(0, "set", x), (15, "set", y), (25, "mode", "off")], "off"),
        "off_on_fast": ([(0, "set", x), (20, "mode", "off"), (30, "on", None)], x),
        "off_range": ([(0, "set", x), (20, "mode", "off"), (60, "range", y)], y),
        "off_twice": ([(0, "set", x), (20, "mode", "off"), (35, "mode", "cool"),
                       (50, "mode", "off")], "off"),
        "cool_off": ([(0, "set", x), (10, "mode", "cool"), (30, "mode", "off")], "off"),
        "off_fan": ([(0, "set", x), (20, "mode", "off"), (40, "fan", fan)], "off"),
        # Mode pairs with no heat_cool command near: does the cloud take one back?
        "cool_off_cool": ([(0, "mode", "cool"), (135, "mode", "off"), (145, "mode", "cool")],
                          "cool"),
        "cool_off_off": ([(0, "mode", "cool"), (135, "mode", "off"), (165, "mode", "cool"),
                          (175, "mode", "off")], "off"),
        "modes": ([(0, "mode", "cool"), (200, "mode", "dry"), (400, "mode", "fan_only"),
                   (600, "mode", "heat"), (800, "mode", "off")], "off"),
        "app_switch": ([(0, "mode", "cool"), (135, "mode", "dry"),
                        (137, "app", {"operationMode": "heat"})], "heat"),
        "off_on_range": ([(0, "set", x), (20, "mode", "off"), (30, "on", None),
                          (35, "set", y)], y),
        # On the same setpoints it can't be told from a unit that fell back: heat_cool wins.
        "app_cool_same": ([(0, "set", x), (20, "mode", "off"), (60, "on", None),
                           (120, "app", {"operationMode": "cool"}), (130, "set", y)], y),
        "dry_long": ([(0, "mode", "dry")], "dry"),
        "dry_twice": ([(0, "mode", "dry"), (130, "mode", "dry")], "dry"),
        "dry_after_off": ([(0, "mode", "off"), (130, "mode", "dry")], "dry"),
        "dry_after_fan": ([(0, "mode", "fan_only"), (130, "mode", "dry")], "dry"),
        "fan_long": ([(0, "mode", "fan_only")], "vent"),
        "cool_long": ([(0, "mode", "cool")], "cool"),
        "cool_at110": ([(0, "set", x), (110, "mode", "cool")], "cool"),
        "dry_at110": ([(0, "set", x), (110, "mode", "dry")], "dry"),
        "ranges": ([(0, "set", x), (20, "mode", "off"), (60, "on", None), (90, "set", y),
                    (135, "set", z), (190, "set", x), (230, "set", y)], y),
        "fan_range": ([(0, "set", x), (125, "fan", "low"), (125, "set", y), (160, "fan", fan)], y),
        "fan_late": ([(0, "set", x), (65, "set", y), (300, "fan", "low"), (320, "fan", fan)], y),
        "cool_after": ([(0, "set", x), (20, "mode", "cool")], "cool"),
        "heat_after": ([(0, "set", x), (20, "mode", "heat")], "heat"),
        "app_set_in_hold": ([(0, "set", x), (15, "set", y), (35, "app", {"spCool": F[z[1]]})], y),
        "app_set_after": ([(0, "set", x), (40, "app", {"spHeat": F[z[0]], "spCool": F[z[1]]})], z),
        "range_with_mode": ([(0, "set", x), (15, "range", y)], y),
    }[name]


def want(pair):
    return pair if isinstance(pair, str) else {"operationMode": "auto", "spHeat": F[pair[0]],
                                               "spCool": F[pair[1]]}


class BreakRun(L.Run):
    results, trials_done = None, 0

    async def call(self, unit, what, value):
        entity, t0 = L.CLIMATE[unit.key], self.clock.mono()
        if what == "app":   # another client: straight to the cloud, as the app does
            self.gate("test", unit)
            r = await self.cloud.send(unit.serial, value)
            unit.emit("app_send", commands=value, status=r.status, t0=round(t0, 3))
            return
        if what == "arm":   # the test build's own service
            self.gate("test", unit)
            r = await self.ha.service("kumo_cloud", "test_wait", {"serial": unit.serial, "kind": value})
            unit.emit("arm", wait=value, status=r.status, t0=round(t0, 3))
            return
        service, data = {
            "set": lambda: ("set_temperature", {"target_temp_low": value[0], "target_temp_high": value[1]}),
            "range": lambda: ("set_temperature", {"target_temp_low": value[0],
                                                  "target_temp_high": value[1],
                                                  "hvac_mode": "heat_cool"}),
            "temp": lambda: ("set_temperature", {"temperature": value}),
            "mode": lambda: ("set_hvac_mode", {"hvac_mode": value}),
            "fan": lambda: ("set_fan_mode", {"fan_mode": value}),
            "on": lambda: ("turn_on", {})}[what]()
        self.gate("test", unit)
        try:
            r = await self.ha.service("climate", service, {"entity_id": entity, **data})
            status = r.status
        except Exception as err:  # noqa: BLE001
            status = L.safe(err)
        if status != 200:
            unit.bad_calls.append([service, data, status])
        unit.emit("ha_call", service=service, data=data, status=status,
                  t0=round(t0, 3), t1=round(self.clock.mono(), 3))

    async def ha_view(self, unit, why):
        """What Home Assistant shows, and what its hold and settle check are doing."""
        s = await self.ha.state(L.CLIMATE[unit.key])
        a = (s.body or {}).get("attributes", {}) if isinstance(s.body, dict) else {}
        d = await self.ha.diag(unit.key)
        body = d.body if isinstance(d.body, dict) else {}
        view = {"state": (s.body or {}).get("state") if isinstance(s.body, dict) else None,
                "low": a.get("target_temp_low"), "high": a.get("target_temp_high"),
                "temp": a.get("temperature"), "fan": a.get("fan_mode"),
                "hold": body.get("hold"), "check": body.get("settle_check"),
                "keys": sorted(body)}
        unit.emit("ha_view", why=why, **view)
        return view

    def right(self, unit, expect, rec=None):
        rec = rec or unit.rec or {}
        if unit.cool_f and (L.num(rec.get("spCool")) is False or rec.get("spCool") != F[unit.cool_f]):
            return False
        if isinstance(expect, str):
            return rec.get("operationMode") == expect and rec.get("power") == (expect != "off")
        return L.judge(rec, expect) == "correct" and rec.get("power") == 1

    async def trial(self, unit, name, n, pairs, rng):
        cur, fan = unit.pair_now, unit.fan
        x, y, z = rng.sample([p for p in pairs if p != cur], 3)
        if self.args.plan == "fan":     # to the other speed, once per trial
            now = (await self.ha_view(unit, "fan now"))["fan"]
            fan = unit.fan if now != unit.fan else "medium" if unit.fan == "low" else "low"
        plan, end = steps(name, x, y, z, fan)
        expect = want(end)
        # A cool setpoint set last has to arrive too: a refused call must not pass.
        unit.cool_f = plan[-1][2] if plan[-1][1] == "temp" else None
        unit.bad_calls = []
        unit.trial = f"b{n} {name}"
        unit.emit("trial_start", name=name, before=cur, plan=plan, expect=expect,
                  room=(unit.rec or {}).get("roomTemp"))
        t0, calls = self.clock.mono(), []
        for at, what, value in plan:
            await self.clock.until(t0 + at)
            calls.append(asyncio.ensure_future(self.call(unit, what, value)))
        try:
            await asyncio.gather(*calls)    # a held one returns at once, the others when sent
            await self.clock.sleep(2)
            view = await self.ha_view(unit, "after the last call")
            # Until Home Assistant has nothing left to send.
            sent_by, t_last = self.clock.mono() + 260, self.clock.mono()
            while (view.get("hold") or {}).get("waiting") and self.clock.mono() < sent_by:
                await self.clock.sleep(3)
                view = await self.ha_view(unit, "waiting")
                t_last = self.clock.mono()
            shown = view["state"], view["low"], view["high"]
            unit.emit("ha_sent", after_last_call=round(t_last - t0 - plan[-1][0], 1),
                      still_waiting=bool((view.get("hold") or {}).get("waiting")), shows=shown)
        finally:
            for c in calls:
                c.cancel()
        await self.clock.until(t_last + LOST_AT)
        at_165 = self.right(unit, expect)
        fresh = unit.top is not None and unit.to_local(unit.top) > self.clock.epoch(t_last)
        await self.clock.until(t_last + 205)
        good, waited = self.right(unit, expect), 0
        while not good and waited < REPAIR_WAIT and not self.stop.is_set():
            await self.clock.sleep(5)
            waited += 5
            good = self.right(unit, expect)
        if good and not at_165:
            await self.clock.sleep(45)      # a repair can be undone like any command
            good = self.right(unit, expect)
        view = await self.ha_view(unit, "end")
        outcome = "ok" if good and at_165 else "repaired" if good else "WRONG"
        ha_ok = view["state"] == end if isinstance(end, str) else (
            view["state"] == "heat_cool" and (view["low"], view["high"]) == end)
        # Every report after the last send that showed something else, and until when.
        off_target, since = [], None
        for m, _, _, rec in unit.obs:
            if m < t_last + 8:
                continue
            if not self.right(unit, expect, rec):
                since = since or (m, [rec.get("operationMode"), *L.sp(rec)])
            elif since:
                off_target.append([round(since[0] - t_last, 1), round(m - t_last, 1), since[1]])
                since = None
        if since:
            off_target.append([round(since[0] - t_last, 1), None, since[1]])
        row = {"unit": unit.key, "name": name, "outcome": outcome, "ha_matches": ha_ok,
               "newer_report": fresh, "refused_calls": list(unit.bad_calls), "repair_s": waited or None, "off_target": off_target, "expect": expect,
               "got": [(unit.rec or {}).get("operationMode"), *L.sp(unit.rec or {})]}
        self.results.append(row)
        unit.emit("trial_result", **{k: v for k, v in row.items() if k != "unit"})
        unit.cool_f = None
        if isinstance(end, str) or not good:   # back in heat_cool for the next one
            await self.call(unit, "range", pairs[0])
            await self.clock.sleep(240)
            if not self.right(unit, want(pairs[0])):
                await self.clock.sleep(160)   # the settle check's turn
            end = pairs[0]
        unit.pair_now = end
        if self.args.plan == "fan" and outcome != "ok":
            await self.clock.sleep(130)     # nothing sent close before the next one

    async def unit_run(self, unit, only):
        rng = random.Random(f"{self.args.seed}{unit.key}")
        names = [n for n, k in {"off": PLAN_OFF, "show": PLAN_SHOW, "asked": PLAN_ASKED, "again": PLAN_AGAIN, "checked": PLAN_CHECKED, "dry": PLAN_DRY, "turnon": PLAN_TURNON, "final": PLAN_FINAL, "fan": PLAN_FAN, "wait": PLAN_WAIT, "wait2": PLAN_WAIT2, "wait3": PLAN_WAIT3, "final2": PLAN_FINAL2, "wait4": PLAN_WAIT4}.get(self.args.plan, PLAN).items() for _ in range(k) if not only or n in only]
        rng.shuffle(names)
        while unit.rec is None:     # the poller starts without one
            await self.clock.sleep(1)
        unit.pair_now, unit.cool_f, unit.bad_calls = (60, 80), None, []
        unit.fan = (await self.ha_view(unit, "baseline"))["fan"]
        for n, name in enumerate(names):
            if not self.admit(900):
                unit.emit("out_of_time", left=names[n:])
                break
            room = (unit.rec or {}).get("roomTemp")
            pairs = [p for p in PAIRS if L.num(room) and F[p[0]] <= room - 1 and F[p[1]] >= room + 1]
            if len(pairs) < 4 and L.num(room):
                pairs = [p for p in COLD if F[p[1]] >= room + 1]
            if len(pairs) < 4:
                unit.emit("room_out_of_range", room=room)
                break
            await self.trial(unit, name, n, pairs, rng)

    async def reload_trial(self):
        """The entry is reloaded while every unit has setpoints waiting: they are dropped."""
        units = self.active()
        for unit in units:
            unit.trial = "reload_in_hold"
            await self.call(unit, "set", (62, 77))
        await self.clock.sleep(15)
        for unit in units:
            await self.call(unit, "set", (64, 75))
        await self.clock.sleep(5)
        for unit in units:
            await self.ha_view(unit, "before the reload")
        r = await self.ha.service("homeassistant", "reload_config_entry",
                                  {"entity_id": L.CLIMATE["second_floor"]})
        self.log.emit("reload", status=r.status)
        await self.clock.sleep(230)
        for unit in units:
            view = await self.ha_view(unit, "after the reload")
            row = {"unit": unit.key, "name": "reload_in_hold",
                   "outcome": "ok" if self.right(unit, want((62, 77))) else "WRONG",
                   "ha_matches": (view["low"], view["high"]) == (62, 77),
                   "got": L.sp(unit.rec or {})}
            self.results.append(row)
            unit.emit("trial_result", **{k: v for k, v in row.items() if k != "unit"})

    async def phase(self, name):
        self.results = []
        only = self.args.only
        for unit in self.active():
            unit.touched = True
        self.status("break")
        await self.together([self.unit_run(u, only) for u in self.active()])
        if not only and self.args.plan == "all" and self.admit(600):
            await self.reload_trial()
        self.log.emit("summary", trials=len(self.results), results=self.results)

    async def restore_unit(self, unit):
        """Through Home Assistant, so that nothing of its own is still to be sent
        afterwards; the lab's direct restore only if that is not verified."""
        unit.trial = "restore"
        entity = L.CLIMATE[unit.key]
        since = self.clock.mono()
        r = await self.ha.service("climate", "set_temperature", {
            "entity_id": entity, "hvac_mode": "heat_cool", "target_temp_low": 60,
            "target_temp_high": 80})
        unit.emit("restore_call", status=r.status)
        if getattr(unit, "fan", None):
            await self.ha.service("climate", "set_fan_mode",
                                  {"entity_id": entity, "fan_mode": unit.fan})
        for _ in range(3):   # a wait of up to 120 s, the check at 180 s, a repair
            await self.clock.sleep(215)
            rec = await unit.get("restore check", soft=True)
            newer = unit.top is not None and unit.to_local(unit.top) > self.clock.epoch(since) + 1
            view = await self.ha_view(unit, "restore")
            ok = bool(rec and L.judge(rec, dict(L.HOME)) == "correct" and rec.get("power") == 1
                      and rec.get("connected") is True and newer
                      and not (view.get("hold") or {}).get("waiting"))
            unit.emit("restore_check", ok=ok, record=L.sp(rec), newer_report=newer)
            if ok:
                unit.restored = True
                return True
        return await super().restore_unit(unit)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--minutes", type=float, default=230)
    ap.add_argument("--only", default="")
    ap.add_argument("--plan", choices=("all", "off", "show", "asked", "again", "checked", "dry", "turnon", "final", "fan", "wait", "wait2", "wait3", "final2", "wait4"), default="all")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--listen-min", type=float, default=2)
    ap.add_argument("--failsafe-hours", type=float, default=5)
    a = ap.parse_args()
    args = argparse.Namespace(
        mode="run", out=a.out, apply=a.apply, units=list(L.UNITS), optional=[], phases=["ha_break"],
        minutes=a.minutes, listen_min=a.listen_min, seed=a.seed, foreign_limit=10**9, quiet=False,
        failsafe_hours=a.failsafe_hours, plan=a.plan, only=[n for n in a.only.split(",") if n],
        on_ready=None, on_run=None, on_task=None)
    creds = json.loads(sys.stdin.read())
    clock = L.Clock()
    run_id = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ") + "-run"
    with open(L.HA_SITES, encoding="utf-8") as fh:
        ha = L.RealHA(json.load(fh)["austin"], clock)
    cloud = L.RealCloud({"username": creds["username"], "password": creds["password"]}, clock)
    L.Run = BreakRun
    return asyncio.run(L.live(args, cloud, ha, clock, run_id)).rc


if __name__ == "__main__":
    sys.exit(main())
