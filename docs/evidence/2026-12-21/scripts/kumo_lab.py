"""Live tests of 2026-12-21: why heat_cool setpoints revert (Austin, Kumo Cloud).

One cloud login, one long-lived Socket.IO listener, the units in parallel. Every
GET, POST, push and Home Assistant sample is logged whole (realValues included,
absent / null / {} kept apart) with its start and end time. Serials, ids,
tokens and names are replaced as each line is written: nothing unredacted
reaches disk. Kumo credentials: {"username","password"} as JSON on stdin, never
written or printed. The Home Assistant url and token are read from ha_sites.json.

Modes
  plan      offline: trial orders, the time plan, the power of the S/D comparison.
  selftest  offline: every phase and the failure paths against a simulated cloud
            and Home Assistant, time x200.
  listen    live, read-only: log pushes for --minutes, GET at start and end.
  run       live: preflight -> guards off -> ab -> t4 -> hacmp -> modes ->
            restore -> guards on -> Home Assistant check of heat_cool 60/80.
            (--phases hold runs the second night's phase alone.)
  app       live, Second Floor only: preflight, guards off, baseline 15.5/26.5
            on a newer report, wait for the go file, log 600 s after the change
            Jack makes in the Comfort app, restore, guards on.
  restore   live: only the end of `run` (restore, guards on, check), for use
            after a run that died.

Without --apply a live mode reads only: it prints what it would write and stops.

Phases of `run` (--phases picks a subset, in this order)
  ab     S single send of both setpoints / D the same send again 10 s later /
         A only the active setpoint / I only the inactive one. Blocks of
         S,S,D,D,A,I, shuffled. Watch to +160 s from the first POST, GET, force.
  t4     reset 18/24 (180 s, verified) -> 17/25 -> 15.5/26.5. Pairs 5, 20, 65 s
         apart with the final POST at -5, +5, +30 s from the adapter's 60 s tick;
         one settled control a round (240 s, verified). Watch 360 s, GET, force.
  hacmp  Home Assistant sends 62/78, 64/76, 60/80 F, four blocks, a passive lab
         socket off/on/on/off (reversed on the second unit). No lab GET or force.
  modes  seed auto 17.5/24.5 -> heat (or cool) 18/24 -> only spHeat 17 -> only
         spCool 25 -> auto 15.5/26.5, watch 300 s, GET, force.
  hold   (2026-12-21, second night) does a second command survive if it is held
         until the first one's second application is seen? Second Floor and
         Living/Kitchen: P settled 180 s -> X -> Y, half 18/24 -> 17/25 ->
         15.5/26.5, half reversed, Y due at X+20 s. Arms: smart (Y at the first
         GET with a newer stamp, dated 15 s or more after X, both setpoints on X;
         else at +110 s, or +120 s while an off-target report is unresolved),
         fixed160, flat110, ctl20. Bursts on the same units, as the Comfort
         app sends them: cool held 180 s, then four spCool-only taps asked for
         at +0/2.2/23/24.2 s (26.5 -> 26/25.5/25/24.5, or the mirror). replay
         sends all four; smart, fixed160 and flat110 send the first, merge the
         taps still waiting and send the newest when the hold on the last send
         ends. Every other unit: mode returns
         (auto 17.5/24.5 -> cool 17/25 -> auto 15.5/26.5 after 60 or 300 s).
         Scored on two ordinary GETs, 180 and 200 s after the last send.

Exit code: 0 done and restored; 2 stopped early but restored; 3 a restore, a
guard or the final check is NOT verified (also printed, and in OUT.status.json).
"""
import argparse
import types
import asyncio
import base64
import collections
import datetime
import email.utils
import json
import math
import os
import random
import re
import signal
import statistics
import sys
import time

BASE = "https://app-prod.kumocloud.com/v3"
SOCKET = "https://socket-prod.kumocloud.com"
APPV = "3.2.4"
UNITS = {  # key -> words the zone name must contain
    "second_floor": ("second", "floor"),
    "primary_bedroom": (("primary", "master"), "bedroom"),  # Austin's cloud zone is "Master Bedroom"
    "living_kitchen": ("living", "kitchen"),
}
CLIMATE = {"second_floor": "climate.second_floor",
           "primary_bedroom": "climate.primary_bedroom",
           "living_kitchen": "climate.living_and_kitchen"}
GUARDS = ("automation.thermostat_vacation_restore_heat_cool_on_reconnect",
          "automation.thermostat_vacation_setpoints_wrong_for_1h")
VACATION = "input_boolean.thermostat_vacation_active"
HA_SITES = "ha_sites.json"

AUTO = ("auto", "autoHeat", "autoCool")
LIMITS = {"spHeat": (15.5, 21.0), "spCool": (23.0, 27.0)}   # the approved bands
HEAT = (15.5, 16, 16.5, 17, 17.5, 18)       # kept low so no unit heats
COOL = (24, 24.5, 25, 25.5, 26, 26.5)       # kept high so no unit cools
MARGIN = 1.0                                 # a setpoint stays this far from the room
HOME = {"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5}   # HA's 60/80 F
HOME_F = (60, 80)
WATCHED = ("spHeat", "spCool", "operationMode", "power")
T4_C, T4_A, T4_B = (18, 24), (17, 25), (15.5, 26.5)
WATCH_AB, WATCH_T4, RESET_T4, SETTLED_GAP = 160, 360, 180, 240
RESTORE_WAIT, RECHECK, PRECHECK = 180, 60, 2.0
READ_MAX_AGE = 10      # s: the GET a send is checked against is at most this old
FUTURE_MAX = 60        # s: a report stamped further ahead than this is not believed
IDLE_AFTER = 110       # s after a send before a report counts as an idle tick (the
#                        latest stale answer to a command seen so far came at about 107 s)
FAILSAFE_HOURS = 10
REPORT_MAX_AGE = 1800  # s: and the adapter report in it (the room reading) this old
PAIRS_F = ((62, 78), (64, 76), (60, 80))
HA_PATTERN = (("off", "on", "on", "off"), ("on", "off", "off", "on"))
BUDGET = {"ab": 175, "t4": 240, "hacmp": 40, "modes": 45, "hold": 440}   # minutes
# Phase hold. P, X, Y of the forward direction; reversed it is read backwards.
HOLD_FWD = ((18, 24), (17, 25), (15.5, 26.5))
HOLD_ARMS = ("smart", "fixed160", "flat110", "ctl20", "pilot")
HOLD_N = (16, 6, 4, 6, 0)                    # trials per unit, in the order of HOLD_ARMS
BURST_ARMS = ("smart", "fixed160", "flat110", "replay")   # one-key taps, as the app sends them
BURST_N = (8, 4, 2, 2)                       # trials per unit, in the order of BURST_ARMS
BURST_TAPS = (0, 2.2, 23, 24.2)              # s: when each of the four taps is asked for
BURST_DOWN = (26.5, 26, 25.5, 25, 24.5)      # spCool: the seed, then the taps; up is the mirror
BURST_HEAT = 15.5                            # spHeat stays here through a burst trial
BURST_GAP = {"fixed160": 160, "flat110": 110}   # s a held arm waits after each send
BURST_ROOM = (16.5, 23)                      # C: 15.5/24.5 keeps the margin inside it
HOLD_GAP = {"fixed160": 160, "flat110": 110, "ctl20": 20, "pilot": 20}   # X to Y, s
HOLD_UNITS = ("second_floor", "living_kitchen")   # the pair trials; other units: mode returns
HOLD_DUE = 20          # s after X: the second command exists from here on
HOLD_MATCH_MIN = 15    # s after X: an on-target report dated earlier is the command's echo
HOLD_SKEW_ERR = 0.5    # s: how well the cloud's clock is known (RealCloud.skew)
HOLD_CAP, HOLD_CAP_OFF = 110, 120   # s after X: send anyway; the later one while off target
HOLD_DWELL = 180       # s the first pair is held before X
HOLD_ENDS = (180, 200)  # s after the last send: the two reads that score a trial
HOLD_ROOM = (19, 23)   # C: outside it 18/24 is too near the room
PILOT_WINDOW = 45      # s after Y in which the pilot arm may send Y once more
RET_DWELLS = (60, 300)  # s in cool before the return to auto
RET_N = 20             # mode returns per dwell
RET_SEED = {"operationMode": "auto", "spHeat": 17.5, "spCool": 24.5}
RET_COOL = {"operationMode": "cool", "spHeat": 17, "spCool": 25}
# Field names of the device record: an event we do not know keeps only these.
RECOGNISED = {"deviceSerial", "connected", "date", "updatedAt", "payloadType", "spHeat",
              "spCool", "spAuto", "operationMode", "power", "roomTemp", "realValues",
              "previousOperationMode", "fanSpeed", "airDirection", "humidity", "rssi"}
RESERVE = 20                                 # minutes kept for restore and checks
# The integration's own table (custom_components/kumo_cloud/temperature.py).
F_TO_C = {61: 16.0, 62: 16.5, 63: 17.0, 64: 17.5, 65: 18.0, 66: 18.5, 67: 19.5, 68: 20.0,
          69: 21.0, 70: 21.5, 71: 22.0, 72: 22.5, 73: 23.0, 74: 23.5, 75: 24.0, 76: 24.5,
          77: 25.0, 78: 25.5, 79: 26.0, 80: 26.5}


def f_to_c(f):
    return F_TO_C[f] if f in F_TO_C else round((f - 32) * 5 / 9 * 2) / 2


def c_to_f(c):
    back = {v: k for k, v in F_TO_C.items()}
    return back[c] if c in back else round(c * 9 / 5 + 32)


STALE = "the unit's last report is too old to trust its room reading"


class Abort(Exception):
    """Something unexpected: stop every unit, restore, report."""


class Refused(Exception):
    """A send the limits or the room margin do not allow. Nothing was sent."""


class Stopped(Exception):
    """The run is stopping or out of time: no new test sends."""


def safe(err):
    """An error as text that cannot carry a url, an id or a credential."""
    if isinstance(err, (Abort, Refused, Stopped)):
        return f"{type(err).__name__}: {err}"
    status = getattr(err, "status", None)
    return type(err).__name__ + (f" status={status}" if isinstance(status, int) else "")


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def sp(rec):
    return [rec.get("spHeat"), rec.get("spCool")] if rec else [None, None]


def parse(stamp):
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def iso(epoch):
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def judge(rec, expect):
    """correct / wrong / unknown: a record against the values and mode expected."""
    if not isinstance(rec, dict):
        return "unknown"
    out = "correct"
    for key, want in expect.items():
        got = rec.get(key)
        if key == "operationMode":
            if got is None:
                return "unknown"
            if not (got in AUTO if want == "auto" else got == want):
                out = "wrong"
        elif not num(got):
            return "unknown"
        elif got != want:
            out = "wrong"
    return out


class Clock:
    """Real time, or simulated time running `scale` times faster."""
    def __init__(self, scale=1.0):
        self.scale, self.t0, self.e0 = scale, time.monotonic(), time.time()

    def mono(self):
        return (time.monotonic() - self.t0) * self.scale

    def epoch(self, mono):  # the epoch second of a mono() value
        return self.e0 + mono

    def now(self):
        return self.e0 + self.mono()

    async def sleep(self, seconds):
        await asyncio.sleep(max(0.0, seconds) / self.scale)

    async def until(self, mono):
        await self.sleep(mono - self.mono())


# ---- the log: every line is redacted as it is written ----------------------------

SECRET_WORDS = ("serial", "email", "phone", "ssid", "token", "password", "secret", "firstname",
                "lastname", "username", "address", "latitude", "longitude", "hostname",
                "crypto", "authorization")
SECRET_NAMES = {"id", "mac", "ip", "user", "sid", "uuid"}
SCRUB = ((re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"), "<jwt>"),
         (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{12}\b"), "<uuid>"),
         (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
         (re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b"), "<mac>"),
         (re.compile(r"\b[0-9a-f]{32}\b"), "<hexid>"),
         (re.compile(r"\b[0-9A-HJKMNP-TV-Z]{26}\b"), "<ulid>"))


def secret_key(key):
    if not isinstance(key, str):
        return False
    low = key.lower()
    return (low in SECRET_NAMES or low.endswith("name")
            or key.endswith(("Id", "ID", "_id", "Ids", "_ids"))
            or any(word in low for word in SECRET_WORDS))


class Log:
    def __init__(self, out, clock, run_id, quiet=False):
        self.paths = [f"{out}-{run_id}.jsonl", f"{out}-{run_id}.log"]
        self.jl = open(self.paths[0], "x", buffering=1, encoding="utf-8")
        self.log = open(self.paths[1], "x", buffering=1, encoding="utf-8")
        self.clock, self.quiet, self.run_id, self.replace = clock, quiet, run_id, {}
        self.failed, self.known = None, set(RECOGNISED)

    def learn(self, rec):
        """The field names of a device record are recognised in events too."""
        self.known.update(k for k in rec if isinstance(k, str) and not secret_key(k))

    def shape(self, value, key=None, depth=0):
        """A payload we do not know (an event, an error body): its structure and
        argument count, the fields we recognise (redacted as everywhere), and for
        every other value only its type and size. Unknown text never reaches disk."""
        if isinstance(value, dict) and depth < 6:
            return {self.scrub(str(k)): (self.redact(v, k) if k in self.known or secret_key(k)
                                         else self.shape(v, k, depth + 1))
                    for k, v in list(value.items())[:80]}
        if isinstance(value, (list, tuple)) and depth < 6:
            return [self.shape(v, None, depth + 1) for v in value[:50]]
        if value is None or isinstance(value, bool):
            return value
        return f"<{type(value).__name__} {len(str(value))}>"

    def secret(self, value, alias):
        """Every later line has `value` replaced by `alias`."""
        if value is not None and len(str(value)) >= 4:
            self.replace[str(value)] = alias

    def scrub(self, text):
        for secret in sorted(self.replace, key=len, reverse=True):
            if secret in text:
                text = text.replace(secret, self.replace[secret])
        for pattern, name in SCRUB:
            text = pattern.sub(name, text)
        return text

    def redact(self, value, key=None, force=False):
        force = force or secret_key(key)
        if isinstance(value, dict):
            return {self.scrub(str(k)): self.redact(v, k, force) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact(v, None, force) for v in value]
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, float) and not math.isfinite(value):
            return f"<{value}>"   # NaN and Infinity are not JSON
        if force:
            return self.replace.get(str(value), "<redacted>")
        return self.scrub(value) if isinstance(value, str) else value

    def say(self, text):
        try:
            print(self.scrub(text), flush=True)
        except OSError:  # the terminal is gone; the files still get everything
            pass

    def emit(self, kind, unit="-", trial="-", **data):
        try:
            t, m = self.clock.now(), self.clock.mono()
            data = self.redact(data)
            self.jl.write(json.dumps({"t": iso(t), "m": round(m, 3), "run": self.run_id,
                                      "kind": kind, "unit": unit, "trial": self.scrub(str(trial)),
                                      **data}, default=lambda o: self.scrub(str(o))) + "\n")
            if kind in ("get", "push", "ha_diag"):
                r = data.get("rec") or {}
                data = {"why": data.get("why"), "status": data.get("status"),
                        "mode": r.get("operationMode"), "sp": sp(r),
                        "real": r.get("realValues", "<absent>"),
                        "upd": str(r.get("updatedAt"))[11:23], "date": str(r.get("date"))[11:23]}
            line = f"{iso(t)[11:23]} [{unit} {trial}] {kind} " + " ".join(
                f"{k}={v}" for k, v in data.items() if v is not None)
            self.log.write(line[:900] + "\n")
            if not self.quiet and kind not in ("get", "push", "ha_diag", "baseline", "discover"):
                self.say(line[:260])
        except Exception as err:  # noqa: BLE001  (never raises; the run stops sending)
            self.failed = self.failed or type(err).__name__
            try:
                self.log.write(f"log line lost: {kind} {type(err).__name__}\n")
            except Exception:  # noqa: BLE001
                pass

    def leaks(self, more=()):
        """How many times a known secret occurs in the files written (should be 0)."""
        count = 0
        for path in list(self.paths) + list(more):
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                count += sum(text.count(secret) for secret in self.replace)
        return count



Resp = collections.namedtuple("Resp", "status body t0 t1")


# ---- the cloud -------------------------------------------------------------------
class RealCloud:
    """aiohttp + python-socketio. Imported here so offline modes load neither."""
    def __init__(self, creds, clock):
        self.creds, self.clock, self.log = creds, clock, None
        self.token, self.user, self.exp, self.login_at = None, None, None, 0.0
        self.login_mono = 0.0
        self.session, self.lock, self.skews = None, asyncio.Lock(), collections.deque(maxlen=50)

    @property
    def skew(self):
        """Cloud clock minus ours, from the Date header of the last 50 answers (+-0.5 s)."""
        return statistics.median(self.skews) if len(self.skews) >= 3 else None

    async def open(self):
        import aiohttp
        self.log.secret(self.creds["username"], "<kumo-username>")
        self.log.secret(self.creds["password"], "<kumo-password>")
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        await self.login()

    async def close(self):
        if self.session is not None:
            await self.session.close()

    async def login(self, stale=None):
        async with self.lock:
            if stale is not None and self.token != stale:
                return  # another task already logged in again
            t0, status, res = self.clock.mono(), None, None
            try:
                async with self.session.post(
                        f"{BASE}/login", json={**self.creds, "appVersion": APPV},
                        headers={"x-app-version": APPV, "Content-Type": "application/json"}) as r:
                    status = r.status
                    if status in (200, 201):
                        res = await r.json(content_type=None)
            finally:
                self.log.emit("login", status=status, t0=round(t0, 3),
                              t1=round(self.clock.mono(), 3))
            if not res:
                raise Abort(f"login answered {status}")
            self.token = res["token"]["access"]
            for value in res["token"].values():
                self.log.secret(value, "<token>")
            part = self.token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            self.user, self.exp, self.login_at = claims["id"], claims.get("exp"), time.monotonic()
            self.login_mono = self.clock.mono()
            self.log.secret(self.user, "<kumo-user-id>")
            self.log.emit("login_ok", exp_in=self.exp and round(self.exp - time.time()))

    async def ensure(self, margin=0):
        """A token under 10 minutes old (they last 20) before every request. With a
        margin it logs in that much earlier, so that the request after it does not."""
        if (self.token is None or time.monotonic() - self.login_at > 600 - margin
                or (self.exp and time.time() > self.exp - 300 - margin)):
            await self.login(self.token)

    def headers(self):
        return {"x-app-version": APPV, "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json"}

    async def call(self, method, path, body=None, retry=True, guard=None):
        """One request. After a 401 (refused, nothing done) it logs in again; a GET is
        then repeated here, a POST is handed back so the caller checks again first."""
        for attempt in (1, 2):
            await self.ensure()
            if guard is not None:
                guard()   # the last word before the request goes out; raises to refuse
            token, t0 = self.token, self.clock.mono()
            async with self.session.request(method, BASE + path, headers=self.headers(),
                                            json=body) as r:
                status = r.status
                try:
                    data = await r.json(content_type=None)
                except ValueError:
                    data = None
                t1 = self.clock.mono()
                try:
                    server = email.utils.parsedate_to_datetime(r.headers["Date"]).timestamp()
                    self.skews.append(server + 0.5 - self.clock.epoch((t0 + t1) / 2))
                except (KeyError, TypeError, ValueError):
                    pass
            if status == 401 and attempt == 1:
                self.log.emit("http_retry", method=method, path=path, status=401, repeat=retry)
                await self.login(token)
                if retry:
                    continue
            return Resp(status, data, t0, t1)

    async def get(self, path):
        return await self.call("GET", path)

    async def send(self, serial, commands, guard=None):
        return await self.call("POST", "/devices/send-command",
                               {"deviceSerial": serial, "commands": commands}, retry=False,
                               guard=guard)

    async def connect(self, on_event, on_lost):
        """A new Socket.IO connection with a fresh token. No subscriptions yet."""
        import socketio
        await self.ensure()
        sio = socketio.AsyncClient(reconnection=False, logger=False, engineio_logger=False,
                                   handle_sigint=False)

        @sio.on("*")
        async def _any(event, *args):
            on_event(event, args)

        @sio.event
        async def disconnect(*_):
            on_lost()
        await sio.connect(SOCKET, headers={"Authorization": f"Bearer {self.token}"},
                          auth={"token": self.token}, transports=["websocket", "polling"],
                          wait_timeout=10)
        return sio  # has emit(event, data) and disconnect()


class FakeConn:
    def __init__(self, cloud, on_event, on_lost):
        self.cloud, self.on_event, self.on_lost, self.serials = cloud, on_event, on_lost, set()

    async def emit(self, event, data):
        cloud = self.cloud
        if event == "subscribe" and isinstance(data, tuple):
            self.on_event("subscribed", (f"Successfully subscribed to: {data[1]}",))
            self.on_event("profile_update", ({"userId": cloud.user, "deviceSerial": "SERIAL9",
                                              "note": "eyJhbGciOiJIUzI1.eyJpZCI6IlVTRVIt.c2lnbmF0"},
                                             {"extra": "second argument"}))
        elif event == "subscribe":
            self.serials.add(data)  # then the cached snapshot a subscription returns
            self.on_event("device_update", ({**cloud.recs[data], "date": cloud.stamp()},))
        elif event == "device_status":
            self.on_event("device_status", ({"deviceSerial": data, "connected": True,
                                             "date": cloud.stamp()},))
        elif event == "force_adapter_request":
            async def forced():
                await cloud.clock.sleep(0.6)
                cloud.report(data[0], {}, {})
            cloud.later(forced())

    async def disconnect(self):
        if self in self.cloud.conns:
            self.cloud.conns.remove(self)
            self.on_lost()


class FakeCloud:
    """A simulated cloud and adapters for `selftest`. No network.
    A command is written to the record at once (updatedAt unchanged). The adapter
    reports 1.5 s later with its old values in realValues, 6.5 s later clean, and
    after 40 % of commands a report with the old values 40 s later; a third of
    those stay. Each adapter also reports on its own once a minute. Every send is
    checked here too, against the limits and the room margin: `violations`.
    """
    def __init__(self, clock, rng):
        self.clock, self.rng, self.user, self.skew = clock, rng, "USER-ID-1", 0.0
        self.recs, self.conns, self.tasks, self.sends, self.violations = {}, [], set(), [], []
        self.fail_send, self.deaf, self.log, self.login_mono = {}, set(), None, 0.0
        self.send_times, self.inflight, self.slow = [], 0, {}    # slow: serial -> seconds
        self.mute, self.offline, self.deaf_when = set(), set(), None
        self.refuse_once = set()   # serials whose next POST answers 401
        self.script = None         # (serial, commands) -> (stale, stays) or None: no dice
        self.no_tick = set()       # serials whose adapter does not report on its own
        for i, name in enumerate(("Second Floor", "Primary Bedroom", "Living and Kitchen")):
            serial = f"SERIAL{i}"
            self.recs[serial] = {
                "id": f"uuid-{i}", "deviceSerial": serial, "serialNumber": f"SN0000{i}",
                "power": 1, "operationMode": "autoHeat", "spHeat": 15.5, "spCool": 26.5,
                "roomTemp": 21, "connected": True, "realValues": {},
                "previousOperationMode": "unset", "model": {"brand": "Mitsubishi", "id": "m-1"},
                "updatedAt": self.stamp(), "name": name}

    def stamp(self):
        return iso(self.clock.now())

    def later(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def open(self):
        self.log.secret(self.user, "<kumo-user-id>")

        async def ticker(serial, second):  # the adapter's own report once a minute
            await self.clock.sleep((second - self.clock.now()) % 60)
            while True:
                if serial not in self.no_tick:
                    self.report(serial, {}, self.recs[serial]["realValues"])
                await self.clock.sleep(60)
        for i, serial in enumerate(self.recs):
            self.later(ticker(serial, 53.8 - 7 * i))

    async def close(self):
        for task in list(self.tasks):
            task.cancel()

    async def get(self, path):
        t0 = self.clock.mono()
        await asyncio.sleep(0)
        if path == "/sites/":
            body = [{"id": "site-1", "name": "The House"}]
        elif path.endswith("/zones"):
            body = [{"id": f"zone-{s}", "name": r["name"],
                     "adapter": {"deviceSerial": s, "id": f"ad-{s}", "macAddress": "aa:bb:cc:00:11:22"}}
                    for s, r in self.recs.items()]
        elif path.endswith(("/status", "/profile")):
            body = {"deviceSerial": path.split("/")[2], "ownerId": self.user, "ok": True}
        else:
            body = json.loads(json.dumps(self.recs[path.rsplit("/", 1)[1]]))
        return Resp(200, body, t0, self.clock.mono())

    def report(self, serial, values, real):
        rec = self.recs[serial]
        rec.update(values)
        rec["realValues"], rec["updatedAt"] = real, self.stamp()
        rec["connected"] = serial not in self.offline
        payload = {**rec, "date": self.stamp(), "payloadType": "full"}
        for conn in list(self.conns):
            if serial in conn.serials and serial not in self.mute:
                conn.on_event("device_update", (json.loads(json.dumps(payload)),))

    async def ensure(self, margin=0):
        pass

    async def send(self, serial, commands, guard=None):
        t0 = self.clock.mono()
        await asyncio.sleep(0)
        if guard is not None:
            guard()
        rec = self.recs[serial]
        if serial in self.refuse_once:
            self.refuse_once.discard(serial)
            return Resp(401, {}, t0, self.clock.mono())
        self.sends.append((serial, dict(commands)))
        self.send_times.append(self.clock.mono())
        self.fail_send[serial] = self.fail_send.get(serial, 0) - 1
        if self.fail_send[serial] == 0:
            return Resp(500, {"error": "simulated"}, t0, self.clock.mono())
        old = {k: rec[k] for k in ("spHeat", "spCool", "operationMode")}
        mode = commands.get("operationMode", rec["operationMode"])
        eff = {k: commands.get(k, rec[k]) for k in LIMITS}
        room, home = rec["roomTemp"], commands == HOME
        if any(not lo <= eff[k] <= hi for k, (lo, hi) in LIMITS.items()):
            self.violations.append(("limit", serial, commands))
        if not home and (not num(room) or (mode != "cool" and eff["spHeat"] > room - MARGIN)
                         or (mode != "heat" and eff["spCool"] < room + MARGIN)):
            self.violations.append(("margin", serial, commands, room))
        rec.update(commands)  # the echo: at once, updatedAt unchanged
        new = {k: rec[k] for k in ("spHeat", "spCool")}
        new["operationMode"] = "autoHeat" if mode in AUTO else mode
        back = {k: v for k, v in old.items() if k != "operationMode"}
        stale, stays = self.rng.random() < 0.4, self.rng.random() < 0.33
        scripted = self.script(serial, commands) if self.script is not None else None
        if scripted is not None:
            stale, stays = scripted
        deaf = serial in self.deaf or bool(self.deaf_when and self.deaf_when(serial, commands))
        if self.slow.get(serial):   # the cloud has the command; the answer is slow
            self.inflight += 1
            try:
                await self.clock.sleep(self.slow[serial])
            finally:
                self.inflight -= 1

        async def adapter():
            await self.clock.sleep(1.5)
            if deaf:  # the adapter never took the command
                self.report(serial, old, {})
                return
            self.report(serial, new, {k: v for k, v in back.items() if v != new[k]})
            await self.clock.sleep(5)
            self.report(serial, new, {})
            if stale and all(self.recs[serial][k] == v for k, v in new.items()):
                await self.clock.sleep(33.5)
                if all(self.recs[serial][k] == v for k, v in new.items()):
                    self.report(serial, back, {})
                    if not stays:
                        await self.clock.sleep(5)
                        self.report(serial, new, {})
        self.later(adapter())
        return Resp(200, {"devices": [serial]}, t0, self.clock.mono())

    async def connect(self, on_event, on_lost):
        conn = FakeConn(self, on_event, on_lost)
        self.conns.append(conn)
        return conn


# ---- Home Assistant ------------------------------------------------------------------
class RealHA:
    def __init__(self, site, clock):
        self.url, self.token, self.clock = site["url"].rstrip("/"), site["token"], clock
        self.session, self.paths, self.log = None, {}, None

    async def open(self):
        import aiohttp
        self.log.secret(self.token, "<ha-token>")
        self.log.secret(self.url, "<ha-url>")
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})

    async def close(self):
        if self.session is not None:
            await self.session.close()

    async def call(self, method, path, body=None, text=False):
        t0 = self.clock.mono()
        async with self.session.request(method, self.url + path, json=body) as r:
            try:
                data = await (r.text() if text else r.json(content_type=None))
            except ValueError:
                data = None
            return Resp(r.status, data, t0, self.clock.mono())

    async def state(self, entity):
        return await self.call("GET", f"/api/states/{entity}")

    async def service(self, domain, service, data):
        return await self.call("POST", f"/api/services/{domain}/{service}", data)

    async def tz(self):
        r = await self.call("GET", "/api/config")
        return r.body.get("time_zone") if isinstance(r.body, dict) else None

    async def auto_set(self, ident, config):
        return await self.call("POST", f"/api/config/automation/config/{ident}", config)

    async def auto_get(self, ident):
        return await self.call("GET", f"/api/config/automation/config/{ident}")

    async def auto_delete(self, ident):
        return await self.call("DELETE", f"/api/config/automation/config/{ident}")

    async def auto_entity(self, ident):
        """'entity_id state' of the automation with this id, or 'none'."""
        r = await self.call("POST", "/api/template", {"template": (
            "{%% set a = states.automation | selectattr('attributes.id', 'eq', '%s') | list %%}"
            "{{ a[0].entity_id ~ ' ' ~ a[0].state if a else 'none' }}") % ident}, text=True)
        return (r.body or "").strip() if r.status == 200 else f"status {r.status}"

    async def diag(self, key):
        """The integration's device diagnostics: what its poll and push hold."""
        if key not in self.paths:
            ids = []
            for fn in ("config_entry_id", "device_id"):
                r = await self.call("POST", "/api/template",
                                    {"template": "{{ %s('%s') }}" % (fn, CLIMATE[key])}, text=True)
                value = (r.body or "").strip()
                if r.status != 200 or not value or value == "None":
                    raise Abort(f"{key}: Home Assistant gave no {fn}")
                self.log.secret(value, f"<ha-{fn}>")
                ids.append(value)
            self.paths[key] = f"/api/diagnostics/config_entry/{ids[0]}/device/{ids[1]}"
        r = await self.call("GET", self.paths[key])
        body = r.body.get("data") if isinstance(r.body, dict) else None
        return Resp(r.status, body, r.t0, r.t1)


class FakeHA:
    """Home Assistant for `selftest`: the guards, the flag, and the climate entities."""
    def __init__(self, cloud, clock):
        self.cloud, self.clock, self.log, self.writes = cloud, clock, None, []
        self.states = {VACATION: "on", **{g: "on" for g in GUARDS}}
        self.serial = dict(zip(CLIMATE, cloud.recs, strict=True))
        self.stuck = False  # True: a guard cannot be turned back on
        self.automations = {}

    async def tz(self):
        return "America/Chicago"

    async def auto_set(self, ident, config):
        self.writes.append(("config", "automation", {"entity_id": ident}))
        self.automations[ident] = json.loads(json.dumps(config))
        return Resp(200, {"result": "ok"}, self.clock.mono(), self.clock.mono())

    async def auto_get(self, ident):
        found = ident in self.automations
        return Resp(200 if found else 404, self.automations.get(ident) or {"message": "none"},
                    self.clock.mono(), self.clock.mono())

    async def auto_delete(self, ident):
        self.writes.append(("config", "automation_delete", {"entity_id": ident}))
        self.automations.pop(ident, None)
        return Resp(200, {"result": "ok"}, self.clock.mono(), self.clock.mono())

    async def auto_entity(self, ident):
        return "automation.kumo_lab_failsafe on" if ident in self.automations else "none"

    async def open(self):
        self.log.secret("HA-TOKEN-SECRET", "<ha-token>")

    async def close(self):
        pass

    async def state(self, entity):
        t0 = self.clock.mono()
        await asyncio.sleep(0)
        if entity in self.states:
            body = {"entity_id": entity, "state": self.states[entity], "attributes": {},
                    "context": {"id": "01HZZZZZZZZZZZZZZZZZZZZZZZ", "user_id": "u" * 32}}
        else:
            key = next(k for k, e in CLIMATE.items() if e == entity)
            rec = self.cloud.recs[self.serial[key]]
            mode = rec["operationMode"]
            body = {"entity_id": entity, "state": "heat_cool" if mode in AUTO else mode,
                    "attributes": {"target_temp_low": c_to_f(rec["spHeat"]),
                                   "target_temp_high": c_to_f(rec["spCool"]),
                                   "current_temperature": c_to_f(rec["roomTemp"])
                                   if num(rec["roomTemp"]) else None}}
        return Resp(200, body, t0, self.clock.mono())

    async def service(self, domain, service, data):
        t0 = self.clock.mono()
        self.writes.append((domain, service, dict(data)))
        entity = data["entity_id"]
        if domain == "automation":
            if not (self.stuck and service == "turn_on"):
                self.states[entity] = "on" if service == "turn_on" else "off"
        else:
            key = next(k for k, e in CLIMATE.items() if e == entity)
            await self.clock.sleep(0.5)
            await self.cloud.send(self.serial[key], {"spHeat": f_to_c(data["target_temp_low"]),
                                                     "spCool": f_to_c(data["target_temp_high"])})
        return Resp(200, [], t0, self.clock.mono())

    async def diag(self, key):
        t0 = self.clock.mono()
        await asyncio.sleep(0)
        rec = json.loads(json.dumps(self.cloud.recs[self.serial[key]]))
        return Resp(200, {"device_data": rec, "device_status": {"connected": True},
                          "device_info": {"name": rec["name"]}, "settle_check": None},
                    t0, self.clock.mono())


# ---- the push connection -------------------------------------------------------------
class Listener:
    """One subscription. It subscribes again on every connect, and reconnects itself."""
    def __init__(self, run, units, on_event, force=False, name="listener"):
        self.run, self.units, self.on_event, self.force, self.name = run, units, on_event, force, name
        self.gen, self.conn, self.task, self.closing = 0, None, None, False
        self.down, self.forced_at, self.last_push = asyncio.Event(), None, {}
        self.up_at = None

    async def open(self):
        await self.connect()
        if not self.force:
            self.run.listeners.add(self)   # the heartbeat checks each unit's pushes
            self.task = self.run.spawn(self.supervise())

    async def connect(self):
        run, clock = self.run, self.run.clock
        self.gen += 1
        t0 = clock.mono()
        self.conn = await run.cloud.connect(self.event, self.lost)
        self.up_at = clock.mono()
        run.log.emit("socket_connected", why=self.name, gen=self.gen,
                     t0=round(t0, 3), t1=round(self.up_at, 3))
        await self.conn.emit("subscribe", ("", run.cloud.user))
        for unit in self.units:
            unit.mark_until = max(unit.mark_until, clock.mono() + 20)
            await self.conn.emit("subscribe", unit.serial)
            run.log.emit("socket_subscribe", unit.key, unit.trial, why=self.name, gen=self.gen)
            if self.force:
                await self.conn.emit("device_status", unit.serial)
                await self.conn.emit("force_adapter_request", (unit.serial, "iuStatus"))
                self.forced_at = clock.mono()
                run.log.emit("socket_force", unit.key, unit.trial, why=self.name, gen=self.gen)

    def event(self, event, args):
        try:
            if event == "device_update" and args and isinstance(args[0], dict):
                self.last_push[args[0].get("deviceSerial")] = self.run.clock.mono()
            self.on_event(event, args, self)
        except Exception as err:  # noqa: BLE001  (a callback must not kill the connection)
            self.run.log.emit("callback_error", why=self.name, error=safe(err))

    def lost(self):
        if not self.closing:
            self.down.set()

    def kick(self):
        """Drop the connection and make a new one (it delivered nothing)."""
        self.down.set()

    async def supervise(self):
        run, clock = self.run, self.run.clock
        while True:
            await self.down.wait()
            self.down.clear()
            lost = clock.mono()
            run.log.emit("socket_down", why=self.name, gen=self.gen)
            for unit in self.units:
                unit.flag("socket_gap")
            old, self.conn = self.conn, None
            for delay in (2, 5, 10, 20, 30):
                await clock.sleep(delay)
                try:
                    if old is not None:
                        self.closing = True
                        try:
                            await asyncio.wait_for(old.disconnect(), 10)
                        except Exception:  # noqa: BLE001
                            pass
                        self.closing, old = False, None
                    self.down.clear()
                    await self.connect()
                    break
                except Exception as err:  # noqa: BLE001
                    self.closing = False
                    run.log.emit("socket_retry", why=self.name, error=safe(err))
            else:
                raise Abort("the push connection was lost and did not come back")
            run.log.emit("socket_up", why=self.name, gen=self.gen,
                         gap=round(clock.mono() - lost, 1))

    async def close(self):
        self.closing = True
        self.run.listeners.discard(self)
        if self.task is not None:
            self.task.cancel()
        if self.conn is not None:
            try:
                await asyncio.wait_for(self.conn.disconnect(), 10)
            except Exception as err:  # noqa: BLE001
                self.run.log.emit("socket_close_failed", why=self.name, error=safe(err))


# ---- one unit ----------------------------------------------------------------------
class Unit:
    def __init__(self, key, serial, run):
        self.key, self.serial, self.run = key, serial, run
        self.cloud, self.log, self.clock = run.cloud, run.log, run.clock
        self.trial, self.cur = "setup", None
        self.rec, self.rec_t0, self.top, self.reported = None, -1e9, None, None
        self.obs, self.failures, self.poller, self.fast_until = [], 0, None, -1e9
        self.ha_rec, self.ha_at, self.ha_top, self.ha_reported = None, -1e9, None, None
        self.ha_obs, self.ha_fail = [], 0
        self.posts = []                       # (start, end) of our POSTs, clock.mono()
        self.commanded, self.before = {}, {}  # the last value sent per field, and the one before
        self.seen = {"spHeat": [], "spCool": []}   # values sent or reported, oldest first
        self.sent_sp = {"spHeat": set(), "spCool": set()}   # every setpoint this run sent
        self.stamps, self.mark_until = [], -1e9    # adapter reports nobody asked for
        self.get_new = collections.deque(maxlen=50)
        self.flags, self.expect, self.expect_foreign = [], AUTO, False
        self.suspect = None   # (record before, record read, read start): values moved, stamp did not
        self.touched, self.optional, self.eligible, self.dropped = False, False, True, False
        self.restored, self.why_not = None, None
        self.watch = None       # phase hold: called with every usable GET (and None for a failed one)
        self.pre_stamp = None   # updatedAt (epoch) of the record read just before our last POST

    def emit(self, kind, **data):
        self.log.emit(kind, self.key, self.trial, **data)

    def flag(self, name):
        if name not in self.flags:
            self.flags.append(name)

    def to_local(self, at):
        """A cloud timestamp on our clock."""
        return at - (self.cloud.skew or 0.0)

    # -- observations ------------------------------------------------------------------
    def observe(self, rec, src):
        """Every GET and every push, kept apart even when updatedAt is the same."""
        at, now = parse(rec.get("updatedAt")), self.clock.mono()
        self.obs.append((now, src, at, rec))
        if len(self.obs) > 8000:
            del self.obs[:3000]
        if at is None:
            return
        first = self.top is None
        if not first and at <= self.top:
            return
        self.top, self.reported = at, rec
        for field in self.seen:
            value = rec.get(field)
            if num(value) and value not in self.seen[field]:
                self.seen[field].append(value)
        if src == "get":
            self.get_new.append(now)
        last_post = self.posts[-1][1] if self.posts else -1e9
        # A tick candidate: not the first sight of the record, not asked for by a
        # subscription, a force or a reconnect, and not the answer to a command.
        if (not first and src in ("get", "push") and now > self.mark_until
                and self.to_local(at) - self.clock.epoch(last_post) > IDLE_AFTER):
            self.stamps.append(at)

    def observe_ha(self, rec):
        at, now = parse(rec.get("updatedAt")), self.clock.mono()
        self.ha_rec, self.ha_at = rec, now
        self.ha_obs.append((now, "ha", at, rec))
        if len(self.ha_obs) > 4000:
            del self.ha_obs[:1500]
        if at is not None and (self.ha_top is None or at > self.ha_top):
            self.ha_top, self.ha_reported = at, rec

    async def get(self, why, soft=False):
        """GET the device record. soft: never raises (used while restoring)."""
        t0 = t1 = None
        try:
            status, rec, t0, t1 = await self.cloud.get(f"/devices/{self.serial}")
        except Exception as err:  # noqa: BLE001  (counted; three in a row aborts)
            status, rec = safe(err), None
        if status != 200 or not isinstance(rec, dict):
            self.failures += 1
            self.flag("get_failed")
            self.emit("get", why=why, status=status, failed=self.failures,
                      t0=t0 and round(t0, 3), t1=t1 and round(t1, 3), body=self.log.shape(rec))
            if self.watch is not None:
                self.watch(None, self.clock.mono())
            if status == 429:
                self.run.rate_limited(self)
                await self.clock.sleep(30)
            if self.failures >= 3 and not soft:
                raise Abort(f"{self.key}: three reads failed in a row ({status})")
            return None
        self.log.learn(rec)
        self.emit("get", why=why, status=200, t0=round(t0, 3), t1=round(t1, 3), rec=rec)
        if t0 < self.rec_t0:   # an answer that overtook a later request: logged, not used
            return rec
        old = self.rec
        if self.suspect is not None:
            before, seen, seen_t0, seen_wall = self.suspect
            at = parse(rec.get("updatedAt"))
            if (rec.get("updatedAt") != seen.get("updatedAt") and at is not None
                    and self.to_local(at) <= seen_wall + 1.0):
                # The stamp caught up, dated no later than the read that saw the new
                # values: an adapter report whose values the cloud wrote a moment
                # before its updatedAt (seen live 2026-12-21: ~5 ms). Someone else's
                # command is followed by a report seconds later, so it fails this test.
                self.emit("half_written", was={k: before.get(k) for k in WATCHED},
                          now={k: seen.get(k) for k in WATCHED},
                          stamp=rec.get("updatedAt"), after_s=round(t0 - seen_t0, 3))
                self.suspect = None
            elif rec.get("updatedAt") != seen.get("updatedAt") or t0 - seen_t0 >= 3:
                # Still no new stamp seconds later: a command written by someone else
                # (Home Assistant, the app, a schedule), which keeps the old stamp
                # until the adapter reports.
                self.suspect = None
                # Setpoints this run sent earlier, and nothing else changed: a late
                # report of an old command (2026-12-21, living_kitchen h44), not a writer.
                ours = (all(seen.get(k) in v or seen.get(k) == before.get(k)
                            for k, v in self.sent_sp.items())
                        and all(seen.get(k) == before.get(k) for k in WATCHED
                                if k not in self.sent_sp))
                self.emit("late_revert" if ours else "foreign_write",
                          was={k: before.get(k) for k in WATCHED},
                          now={k: seen.get(k) for k in WATCHED}, expected=self.expect_foreign)
                if not ours and not self.expect_foreign:
                    self.flag("foreign_write")
                    self.run.foreign(self)
        if (self.suspect is None and old is not None
                and rec.get("updatedAt") == old.get("updatedAt")
                and any(rec.get(k) != old.get(k) for k in WATCHED)
                and not any(end >= self.rec_t0 for _, end in self.posts[-3:])):
            # Values moved under the same stamp with no POST of ours: decided by the
            # next reads (half-written report, or someone else's command).
            self.suspect = (old, rec, t0, self.clock.now())
            self.emit("unstamped_change", was={k: old.get(k) for k in WATCHED},
                      now={k: rec.get(k) for k in WATCHED})
        self.rec, self.rec_t0 = rec, t0
        self.observe(rec, "get")
        if self.watch is not None:   # GETs only: a push never reaches the hold detector
            self.watch(rec, t1)
        if rec.get("connected") is True:
            self.failures = 0
        elif not soft:
            if rec.get("connected") is False:
                raise Abort(f"{self.key}: the cloud says the unit is disconnected")
            self.failures += 1
            self.flag("connected_unknown")
            if self.failures >= 3:
                raise Abort(f"{self.key}: the record has no `connected: true`")
        return rec

    async def poll(self):
        """Once a second for 25 s after a send (or while asked to), then every 5 s."""
        while not self.dropped:
            await self.get("poll")
            last = self.posts[-1][1] if self.posts else -1e9
            now = self.clock.mono()
            await self.clock.sleep(1 if now - last < 25 or now < self.fast_until else 5)

    # -- sending -----------------------------------------------------------------------
    def check(self, commands, rec, kind="test", need_mode=None, reported=None):
        """Why this send is not allowed, or None. Looks at the pair the unit would
        hold afterwards against a finite room reading from a recent report. The side
        not sent is taken both from the record and from the adapter's last report
        (the record may still show a command the adapter never took)."""
        if not isinstance(rec, dict):
            return "no fresh reading of the unit"
        if kind != "restore":
            if rec.get("connected") is not True:
                return "the unit is not shown as connected"
            at = parse(rec.get("updatedAt"))
            if at is None or self.clock.now() - self.to_local(at) > REPORT_MAX_AGE:
                return STALE
            if self.to_local(at) - self.clock.now() > FUTURE_MAX:
                return "the unit's last report is stamped in the future"
            if need_mode and (rec.get("operationMode") != need_mode
                              or (reported or rec).get("operationMode") != need_mode):
                return f"the stage is no longer {need_mode}"
            if rec.get("power") != 1:
                raise Abort(f"{self.key}: power is {rec.get('power')}, expected 1")
            if rec.get("operationMode") not in self.expect:
                raise Abort(f"{self.key}: mode is {rec.get('operationMode')}, "
                            f"expected one of {'/'.join(self.expect)}")
        room = rec.get("roomTemp")
        if not num(room):
            return "no room temperature"
        mode = commands.get("operationMode", rec.get("operationMode"))
        if mode not in AUTO + ("heat", "cool"):
            return f"mode {mode}"
        for view in [rec] + ([reported] if reported and kind != "restore" else []):
            eff = {f: commands.get(f, view.get(f)) for f in LIMITS}
            for field, (low, high) in LIMITS.items():
                if not num(eff[field]) or not low <= eff[field] <= high:
                    return f"{field} {eff[field]} is outside {low}-{high}"
            if mode != "cool" and eff["spHeat"] > room - MARGIN:
                return f"spHeat {eff['spHeat']} is within {MARGIN} of the room ({room})"
            if mode != "heat" and eff["spCool"] < room + MARGIN:
                return f"spCool {eff['spCool']} is within {MARGIN} of the room ({room})"
        return None

    def sent(self, commands):
        for field in self.seen:
            value = commands.get(field)
            if value is not None and self.commanded.get(field) != value:
                self.before[field], self.commanded[field] = self.commanded.get(field), value
                if value not in self.seen[field]:
                    self.seen[field].append(value)

    async def send(self, commands, why, at=None, kind="test", need_mode=None, extra=None):
        """One POST. The stop flag, the limits and the room margin are checked against
        a GET made PRECHECK seconds before, and once more, without any wait in
        between, at the moment the request goes out (`final`): the stop flag, the
        cutoff, the newest reading the unit has and its age. The login is renewed
        before the GET, not after it. After a 401 (the cloud refused; nothing was
        applied) all of it runs again before the one repeat. A restore skips the
        margin and age checks: 15.5/26.5 auto is the approved state of the house.
        `extra` is one more check at the moment of sending; it raises Refused."""
        for attempt in (1, 2):
            self.run.gate(kind, self)
            if at is not None and attempt == 1:
                await self.clock.until(at - PRECHECK)
            try:
                await self.cloud.ensure(60)   # no login between the check and the POST
            except Exception as err:  # noqa: BLE001
                if kind != "restore":
                    raise Abort(f"{self.key}: no login before a send ({safe(err)})") from None
            rec = await self.get("pre-send", soft=kind == "restore")
            reason = self.check(commands, rec, kind, need_mode, self.reported)
            if reason == STALE and at is None:   # ask the adapter for a report, once
                await self.fresh("stale reading")
                rec = await self.get("pre-send")
                reason = self.check(commands, rec, kind, need_mode, self.reported)
            if not reason and rec is not self.rec:
                reason = "the reading was overtaken by a newer one"
            if at is not None and attempt == 1 and not reason:
                await self.clock.until(at)
            if reason:
                self.emit("send_refused" if kind != "restore" else "restore_note", why=why,
                          commands=commands, reason=reason, room=(rec or {}).get("roomTemp"))
                if kind != "restore":
                    raise Refused(reason)
            self.run.gate(kind, self)
            if self.key not in self.run.journaled:   # on disk before the first POST
                try:
                    self.run.intent("unit", unit=self.key)
                    self.run.journaled.add(self.key)
                except OSError as err:
                    if kind != "restore":
                        raise Abort("the intent journal could not be written "
                                    f"({type(err).__name__})") from None
            self.touched = True

            def final(kind=kind):
                self.run.gate(kind, self)
                if kind == "restore":
                    return
                if self.clock.mono() - self.rec_t0 > READ_MAX_AGE:
                    raise Refused("the newest reading is too old at the moment of sending")
                late = self.check(commands, self.rec, kind, need_mode, self.reported)
                if late:
                    raise Refused(late)
                if extra is not None:
                    extra()
            self.pre_stamp = parse((self.rec or {}).get("updatedAt"))
            t0, body = self.clock.mono(), None
            try:
                status, body, t0, t1 = await self.cloud.send(self.serial, commands, final)
            except Refused as err:
                self.emit("send_refused", why=why, commands=commands, reason=str(err),
                          at="dispatch", room=(self.rec or {}).get("roomTemp"))
                raise
            except (Stopped, Abort):
                raise
            except Exception as err:  # noqa: BLE001  (the cloud may or may not have it)
                status, t1 = safe(err), self.clock.mono()
            if status != 401:
                self.posts.append((t0, t1))
                for key, values in self.sent_sp.items():
                    if key in commands:
                        values.add(commands[key])
                if self.cur is not None and kind == "test":
                    self.cur["posts"].append((t0, t1))
            self.emit("send", why=why, send_kind=kind, commands=commands, status=status,
                      body=body, attempt=attempt, t0=round(t0, 3), t1=round(t1, 3),
                      utc0=iso(self.clock.epoch(t0)), utc1=iso(self.clock.epoch(t1)),
                      room=(self.rec or {}).get("roomTemp"), skew=self.cloud.skew,
                      read_age=round(t0 - self.rec_t0, 2))
            if status == 401 and attempt == 1:
                continue
            if status != 200:
                raise Abort(f"{self.key}: send-command answered {status}")
            self.sent(commands)
            return t0

    async def fresh(self, why, soft=False, timeout=15):
        """What the adapter reports when asked on a new connection, as the app does.
        Every device_update is kept as a candidate: `snapshot` (not newer than the
        GET taken before subscribing: the cached record), `newer` (newer than that
        GET but stamped before the force request: a report the adapter made anyway),
        `forced` (stamped after the request went out). The wait ends at the first
        forced one or after the timeout; a GET follows 5 s after a forced one. The
        result is the first forced candidate, else the newest newer one. It is what
        the adapter REPORTED; a periodic report can land in the same moment, and
        nothing here proves what the indoor unit does.
        """
        before = await self.get("pre-force", soft=soft)
        bar = parse(before.get("updatedAt")) if before else None
        got, cands = asyncio.Event(), []

        def on_event(event, args, lis):
            p = args[0] if args else None
            if not (event == "device_update" and isinstance(p, dict)
                    and p.get("deviceSerial") == self.serial):
                self.emit("event", why="force", gen=lis.gen, event=event, n_args=len(args),
                          args=self.log.shape(list(args)))
                return
            at = parse(p.get("updatedAt"))
            if bar is None or at is None:
                label = "unknown"
            elif at <= bar:
                label = "snapshot"
            elif lis.forced_at is None or self.to_local(at) < self.clock.epoch(lis.forced_at):
                label = "newer"
            else:
                label = "forced"
            cands.append({"how": label, "at": at, "rec": p,
                          "recv": round(self.clock.mono() - start, 2)})
            self.emit("push", why=f"force:{label}", gen=lis.gen, event=event, rec=p,
                      n_args=len(args), more=self.log.shape(list(args[1:])) or None)
            self.observe(p, "force")
            if label == "forced":
                got.set()
        start = self.clock.mono()
        self.mark_until = start + 60
        lis, follow = Listener(self.run, [self], on_event, force=True, name="force"), None
        try:
            await lis.open()
            try:
                await asyncio.wait_for(got.wait(), timeout / self.clock.scale)
                await self.clock.sleep(5)
            except TimeoutError:
                pass
        except Exception as err:  # noqa: BLE001  (no forced report is a result, not a stop)
            self.emit("force_failed", why=why, error=safe(err))
        finally:
            await lis.close()
        follow = await self.get("post-force", soft=soft)
        forced = [c for c in cands if c["how"] == "forced"]
        newer = sorted((c for c in cands if c["how"] == "newer"), key=lambda c: c["at"])
        hit = forced[0] if forced else newer[-1] if newer else None
        if hit is None and follow and bar is not None and (
                parse(follow.get("updatedAt")) or 0) > bar:
            hit = {"how": "newer_by_get", "rec": follow}
        self.mark_until = self.clock.mono() + 20
        out = {"how": hit["how"] if hit else "none", "rec": hit["rec"] if hit else None,
               "followup": follow,
               "candidates": [{"how": c["how"], "upd": c["rec"].get("updatedAt"),
                               "sp": sp(c["rec"]), "mode": c["rec"].get("operationMode"),
                               "real": c["rec"].get("realValues", "<absent>"),
                               "recv": c["recv"]} for c in cands]}
        self.emit("fresh", why=why, how=out["how"], sp=sp(out["rec"]),
                  mode=(out["rec"] or {}).get("operationMode"),
                  real=(out["rec"] or {}).get("realValues", "<absent>"),
                  candidates=out["candidates"], secs=round(self.clock.mono() - start, 1),
                  since_post=round(self.clock.mono() - self.posts[-1][1], 1) if self.posts else None)
        return out

    def fresh_part(self, fresh, expect):
        ok = fresh["how"] in ("forced", "newer", "newer_by_get")
        return {"how": fresh["how"], "sp": sp(fresh["rec"]),
                "state": judge(fresh["rec"], expect) if ok else "unknown",
                "real": (fresh["rec"] or {}).get("realValues", "<absent>"),
                "followup": judge(fresh["followup"], expect),
                "candidates": fresh["candidates"]}

    # -- a trial -----------------------------------------------------------------------
    def pick(self, rng, field, rec):
        """A grid value for `field`: clear of the room, and not a value the unit holds,
        was last sent, or was sent the time before (so a revert can be told apart)."""
        room = rec.get("roomTemp")
        if not num(room):
            return None
        grid = ([v for v in HEAT if v <= room - MARGIN] if field == "spHeat"
                else [v for v in COOL if v >= room + MARGIN])
        avoid = {self.commanded.get(field), self.before.get(field), rec.get(field),
                 (self.reported or {}).get(field)}
        grid = [v for v in grid if v not in avoid]
        return rng.choice(grid) if grid else None

    def begin(self, arm, target, mode="auto", ha=False, prev=None, **info):
        """Start a trial: what the unit held, and which older values a revert could show."""
        held = (self.ha_reported if ha else self.reported) or {}
        record = (self.ha_rec if ha else self.rec) or {}
        fields = [f for f in target if f in self.seen]
        self.flags = []
        self.cur = {
            "arm": arm, "target": target, "expect": {"operationMode": mode, **target},
            "base": self.ha_top if ha else self.top, "start": self.clock.mono(),
            "held": {k: held.get(k) for k in WATCHED},
            "record": {k: record.get(k) for k in WATCHED},
            "prev": prev or {f: self.commanded.get(f, held.get(f)) for f in fields},
            "older": {f: list(self.seen[f]) for f in self.seen},
            "posts": [], "age": round(self.clock.mono() - self.run.t0), "ha": ha,
            "auth_age": round(self.clock.mono() - self.cloud.login_mono),
            "socket_gen": getattr(self.run.listener, "gen", None),
            "socket_age": round(self.clock.mono() - self.run.listener.up_at)
            if getattr(self.run.listener, "up_at", None) is not None else None,
            "room": record.get("roomTemp"), **info}
        self.emit("trial_start", **{k: v for k, v in self.cur.items()
                                    if k not in ("posts", "start", "older")})
        return self.cur

    def score(self, t, end, fresh=None, window=(10, 160), ref=0, cut=None):
        """What the adapter reports of this trial showed. Reports are ordered by their
        own stamp (updatedAt); only reports newer than the one held before the trial
        count, so a late push of an older report is never taken for a new one."""
        obs = self.ha_obs if t["ha"] else self.obs
        target, expect = t["target"], t["expect"]
        fields = [f for f in target if f in self.seen]
        zero = self.clock.epoch(t["posts"][ref][0]) if t["posts"] else self.clock.epoch(t["start"])
        rows, seen_rows = [], set()
        for mono, src, at, rec in obs:
            if mono < t["start"] or at is None or (t["base"] is not None and at <= t["base"]):
                continue
            if cut is not None and mono > cut:   # the watch ended: later rows are not it
                continue
            ident = (at, src, json.dumps([rec.get(k) for k in WATCHED] + [rec.get("realValues")],
                                         sort_keys=True, default=str))
            if ident in seen_rows:
                continue
            seen_rows.add(ident)
            state = {}
            for f in fields:
                got = rec.get(f)
                state[f] = ("unknown" if not num(got) else "match" if got == target[f]
                            else "prev" if got == t["prev"].get(f)
                            else "older" if got in t["older"][f] else "unexpected")
            overlay = src in ("get", "ha") and any(
                self.clock.epoch(p1) >= self.to_local(at) - 1 and p0 <= mono
                for p0, p1 in t["posts"])
            rows.append({"upd": rec.get("updatedAt"), "at": at, "overlay": overlay,
                         "rel": round(self.to_local(at) - zero, 1),
                         "recv": round(self.clock.epoch(mono) - zero, 1), "src": src,
                         "sp": sp(rec), "mode": rec.get("operationMode"),
                         "power": rec.get("power"), "real": rec.get("realValues", "<absent>"),
                         "prev_mode": rec.get("previousOperationMode"),
                         "date": rec.get("date"), "state": state})
        rows.sort(key=lambda r: (r["at"], r["recv"]))
        # One report per updatedAt. Its content is the first observation that cannot
        # carry a command of this trial: the cloud writes a command into the record
        # without moving updatedAt, so a GET made after a POST may show the command
        # laid over an older report (`overlay`). Such a row is never the evidence.
        reports, flags = [], list(self.flags)
        for at in sorted({r["at"] for r in rows}):
            group = [r for r in rows if r["at"] == at]
            pure = [r for r in group if not r["overlay"]]
            if not pure:
                flags.append("report_content_unknown")
                reports.append({**group[0], "state": {f: "unknown" for f in fields},
                                "sp": [None, None], "mode": None})
                continue
            differ = lambda g: any(r["state"] != g[0]["state"] or r["mode"] != g[0]["mode"]  # noqa: E731
                                   for r in g)
            if differ(pure):
                # A GET can show the NEXT report's values a moment before its stamp
                # (half-written, 272 times on 2026-12-21). Such a read is not this
                # report: it is left out before the sources are compared.
                later = [r for r in rows if r["at"] > at and not r["overlay"]]
                kept = [r for r in pure if not (r["src"] == "get" and any(
                    n["sp"] == r["sp"] and n["mode"] == r["mode"] and n["rel"] <= r["recv"] + 1.0
                    for n in later))]
                if kept and len(kept) < len(pure) and not differ(kept):
                    flags.append("half_written_read")
                    reports.append(kept[0])
                    continue
            if differ(pure):
                # Two sources, one stamp, different content: neither is believed.
                flags.append("sources_disagree")
                reports.append({**pure[0], "state": {f: "unknown" for f in fields},
                                "sp": [None, None], "mode": None})
                continue
            reports.append(pure[0])
        mode_ok = lambda r: judge({"operationMode": r["mode"]},  # noqa: E731
                                  {"operationMode": expect["operationMode"]}) == "correct"
        # A match is a report stamped after the POST, in the expected mode.
        matched = next((i for i, r in enumerate(reports)
                        if fields and r["rel"] >= 0 and mode_ok(r)
                        and all(s == "match" for s in r["state"].values())), None)
        since = [r for r in reports if r["rel"] >= 0]
        last_post = self.clock.epoch(t["posts"][-1][1]) if t["posts"] else None
        end_at = parse((end or {}).get("updatedAt"))
        end_is_report = bool(end_at is not None and last_post is not None
                             and self.to_local(end_at) > last_post + 1)
        prior = lambda r: any(s in ("prev", "older") for s in r["state"].values())  # noqa: E731
        after = reports[matched + 1:] if matched is not None else []
        bounces = [r for r in after if prior(r)]
        early = [r for r in (reports if matched is None else reports[:matched]) if prior(r)]
        untouched = [{"rel": r["rel"], f: r["sp"][i]}
                     for r in reports for i, f in enumerate(("spHeat", "spCool"))
                     if f not in target and num(r["sp"][i]) and r["sp"][i] != t["held"].get(f)]
        modes = [t["held"].get("operationMode")] + [r["mode"] for r in reports]
        markers = t.get("markers") or {}
        res = {k: v for k, v in t.items() if k not in ("start", "older", "base")}
        res.update(
            posts=[[round(a, 3), round(b, 3)] for a, b in t["posts"]],
            reports=[{k: v for k, v in r.items() if k != "at"} for r in rows],
            n_reports=len(reports), skew=self.cloud.skew if not t["ha"] else None,
            first_match=reports[matched]["rel"] if matched is not None else None,
            never_matched=matched is None,
            early_prior=[r["rel"] for r in early],
            bounce=bool(bounces), bounces=[{"rel": r["rel"], "sp": r["sp"], "state": r["state"],
                                           "real": r["real"]} for r in bounces],
            bounce_win=any(window[0] <= r["rel"] <= window[1] for r in bounces),
            window=list(window),
            last_report=judge({**dict(zip(("spHeat", "spCool"), since[-1]["sp"], strict=True)),
                               "operationMode": since[-1]["mode"]}, expect)
            if since else "unknown",
            untouched=untouched,
            stage_flip=len({m for m in modes if m is not None}) > 1, modes=modes,
            marker_rows=[r["rel"] for r in reports
                         if any(r["sp"][i] == markers.get(f)
                                for i, f in enumerate(("spHeat", "spCool")))],
            # The record counts as an end state only if it carries a report stamped
            # after the last POST; before that it may be nothing but the echo.
            end_get={"state": judge(end, expect) if end_is_report else "unknown",
                     "echo_only": bool(end) and not end_is_report, "sp": sp(end),
                     "mode": (end or {}).get("operationMode"),
                     "real": (end or {}).get("realValues", "<absent>"),
                     "upd": (end or {}).get("updatedAt"),
                     "newer": bool(end and t["base"] is not None
                                   and (parse(end.get("updatedAt")) or 0) > t["base"])},
            flags=sorted(set(flags)) + ([] if reports else ["no_newer_report"]))
        if fresh is not None:
            res["fresh"] = self.fresh_part(fresh, expect)
        res["verified"] = res["last_report"] == "correct"
        return res

    async def finish(self, t, until, force=True, window=(10, 160), ref=0):
        """Watch to `until` and read the record: the watch is scored on what was seen
        up to that GET and nothing later. Only then (force) is the adapter asked;
        that answer is kept apart. A wrong result is read again RECHECK seconds
        later before it is called a loss."""
        await self.clock.until(until)
        end = await self.get("end of watch")
        res = self.score(t, end, None, window, ref, cut=self.clock.mono())
        if force:
            res["fresh"] = self.fresh_part(await self.fresh("end of watch"), t["expect"])
        if force and "wrong" in (res["end_get"]["state"], res["fresh"]["state"]):
            await self.clock.sleep(RECHECK)
            again = await self.get("recheck")
            f2 = self.fresh_part(await self.fresh("recheck"), t["expect"])
            get2 = judge(again, t["expect"])
            res["recheck"] = {"get": get2, "fresh": f2["state"], "how": f2["how"],
                              "sp": sp(again), "real": (again or {}).get("realValues", "<absent>"),
                              "candidates": f2["candidates"]}
            # The adapter's own answer decides; the record alone is the weaker call.
            res["loss"] = ("persistent" if f2["state"] == "wrong"
                           else ("record_stale" if get2 == "wrong" else "recovered")
                           if f2["state"] == "correct"
                           else "persistent_by_record" if get2 == "wrong"
                           else "recovered" if get2 == "correct" else "unknown")
        self.emit("trial_end", **res)
        self.cur = None
        return res

    async def step(self, label, arm, commands, wait, force=False, mode="auto", **info):
        """One send and its watch. None when the send was not allowed."""
        self.trial = label
        await self.get("trial start")
        t = self.begin(arm, commands, mode=commands.get("operationMode", mode), **info)
        try:
            await self.send(commands, "first")
        except Refused as err:
            self.emit("trial_skip", arm=arm, reason=str(err))
            self.cur = None
            return None
        return await self.finish(t, self.posts[-1][0] + wait, force=force, window=(10, wait))

    def confirmed(self, expect, since):
        """The newest adapter report is stamped after `since` (a POST's end) and shows
        the values and mode expected. An echo cannot pass: it has no new stamp."""
        return bool(self.top is not None and self.reported is not None
                    and self.to_local(self.top) > self.clock.epoch(since) + 1
                    and judge(self.reported, expect) == "correct"
                    and self.reported.get("power") == 1
                    and self.reported.get("connected") is True)

    async def settle(self, label, arm, commands, wait, **info):
        """A send that must be in place before the next step: one more try if the
        newest report does not show it. None: not allowed. Else the last result."""
        res = None
        for attempt in ("", " again"):
            res = await self.step(label + attempt, arm, commands, wait, **info)
            if res is None or (res["verified"] and self.confirmed(
                    {"operationMode": "auto", **commands}, self.posts[-1][1])):
                return res
            res["verified"] = False
        return res

    def tick(self):
        """The adapter's 60 s report tick, in cloud time, from at least three reports
        nobody asked for that sit within 3 s of one 60 s grid over two intervals."""
        recent = [s for s in self.stamps if s > (self.top or 0) - 900][-12:]
        out = {"ok": False, "stamps": [iso(s) for s in recent]}
        if len(recent) < 3:
            return {**out, "why": "fewer than three idle reports"}
        off = lambda s, c: ((s - c + 30) % 60) - 30  # noqa: E731
        # The grid most reports agree on; a late answer to a command is left out.
        best = max(([s for s in recent if abs(off(s, c)) <= 3] for c in recent), key=len)
        x = sum(math.cos(s % 60 / 60 * math.tau) for s in best)
        y = sum(math.sin(s % 60 / 60 * math.tau) for s in best)
        mean = (math.atan2(y, x) / math.tau * 60) % 60
        resid = [round(off(s, mean), 2) for s in recent]
        used = [s for s in recent if abs(off(s, mean)) <= 3]
        intervals = sum(1 for a, b in zip(used, used[1:], strict=False)
                        if round((b - a) / 60) >= 1 and abs(b - a - 60 * round((b - a) / 60)) <= 3)
        ok = len(used) >= 3 and intervals >= 2 and 2 * len(used) >= len(recent)
        return {**out, "ok": ok, "tick": round(mean, 2), "resid": resid, "used": len(used),
                "intervals": intervals,
                "why": None if ok else "the idle reports do not sit on one 60 s grid"}

    def when(self, fit, phase, earliest):
        """The first moment from `earliest` that is `phase` s after a tick."""
        cloud_now = self.clock.epoch(earliest) + (self.cloud.skew or 0.0)
        return earliest + (fit["tick"] + phase - cloud_now) % 60


# ---- phase ab ---------------------------------------------------------------------
def ab_order(key, seed, blocks):
    rng = random.Random(f"{seed}:{key}:ab")
    order = []
    for _ in range(blocks):
        block = ["S", "S", "D", "D", "A", "I"]
        rng.shuffle(block)
        order += block
    return order


async def run_ab(unit, run):
    rng = random.Random(f"{run.args.seed}:{unit.key}:values")
    skipped = 0
    for n, arm in enumerate(ab_order(unit.key, run.args.seed, run.args.blocks), 1):
        block = (n - 1) // 6 + 1
        if not run.admit(WATCH_AB + 60):
            unit.emit("out_of_time", phase="ab", done=n - 1)
            return
        unit.trial = f"ab{block}.{n} {arm}"
        rec = await unit.get("trial start")
        mode = (rec or {}).get("operationMode")
        active = {"autoHeat": "spHeat", "autoCool": "spCool"}.get(mode)
        why = None
        if not rec:
            why = "no reading"
        elif arm in ("A", "I") and active is None:
            why = f"stage unknown (mode {mode})"   # a skip, never an S
        else:
            if arm in ("S", "D"):
                target = {"spHeat": unit.pick(rng, "spHeat", rec),
                          "spCool": unit.pick(rng, "spCool", rec)}
            else:
                field = active if arm == "A" else ("spCool" if active == "spHeat" else "spHeat")
                target = {field: unit.pick(rng, field, rec)}
            if None in target.values():
                why = f"no value clear of the room ({rec.get('roomTemp')})"
        t = None
        if why is None:
            t = unit.begin(arm, target, block=block, n=n, stage=mode)
            try:
                first = await unit.send(target, "first",
                                        need_mode=mode if arm in ("A", "I") else None)
                if arm == "D":
                    try:
                        second = await unit.send(target, "second, the same", at=first + 10)
                        unit.cur.update(gap_planned=10, gap_got=round(second - first, 2))
                    except Refused:
                        unit.flag("incomplete")
            except Refused as err:
                why, unit.cur = str(err), None
        if why is not None:
            unit.emit("trial_skip", arm=arm, block=block, n=n, reason=why)
            skipped += 1
            if skipped >= 6:
                unit.emit("unit_stopped", phase="ab", why="six trials in a row could not run")
                return
            await unit.clock.sleep(30)
            continue
        skipped = 0
        await unit.finish(t, first + WATCH_AB, window=(10, WATCH_AB))


# ---- phase t4 ---------------------------------------------------------------------
def t4_order(key, seed, rounds):
    rng = random.Random(f"{seed}:{key}:t4")
    order = []
    for r in range(rounds):
        block = [("settled", -5 if r % 2 == 0 else 5)] + [
            (gap, phase) for gap in (5, 20, 65) for phase in (-5, 5, 30)]
        rng.shuffle(block)
        order += block
    return order


def pair(v):
    return {"spHeat": v[0], "spCool": v[1]}


async def run_t4(unit, run):
    clock = unit.clock
    for n, (gap, phase) in enumerate(t4_order(unit.key, run.args.seed, run.args.rounds), 1):
        if not run.admit(RESET_T4 + SETTLED_GAP + WATCH_T4 + 180):
            unit.emit("out_of_time", phase="t4", done=n - 1)
            return
        name = f"t4.{n} {gap}/{phase:+d}"
        # 18/24 must be what the adapter last reported, 180 s after the reset.
        reset = await unit.settle(f"{name} reset", "t4-reset", pair(T4_C), RESET_T4)
        unit.trial = name
        if reset is None or not reset["verified"]:
            unit.emit("trial_skip", arm="t4", n=n, gap=gap, phase=phase,
                      reason="the room is outside 19-23 C: 18/24 could run the unit"
                      if reset is None else "the reset to 18/24 was not verified, twice")
            await clock.sleep(120 if reset is None else 0)
            continue
        fit = unit.tick()
        t = unit.begin("t4", pair(T4_B), prev=pair(T4_A), n=n, gap=gap, phase=phase,
                       round=(n - 1) // 10 + 1)
        settled = None
        try:
            if gap == "settled":
                first = await unit.send(pair(T4_A), "first")
                await clock.until(first + SETTLED_GAP)
                await unit.get("settled check")
                settled = unit.confirmed({"operationMode": "auto", **pair(T4_A)},
                                         t["posts"][-1][1])
                if not settled:   # 17/25 is not in place: this is no settled control
                    unit.emit("trial_skip", arm="t4", n=n, gap=gap, phase=phase,
                              reason="the settled 17/25 was not verified; 15.5/26.5 not sent")
                    unit.cur = None
                    raise Refused("settled control not verified")
                fit = unit.tick()
                final_at = unit.when(fit, phase, clock.mono() + 3) if fit["ok"] else clock.mono() + 3
            elif fit["ok"]:
                final_at = unit.when(fit, phase, clock.mono() + 3 + gap)
                await unit.send(pair(T4_A), "first", at=final_at - gap)
            else:   # no tick to aim at: the gap is still valid, the phase is unknown
                first = await unit.send(pair(T4_A), "first", at=clock.mono() + 3)
                final_at = first + gap
            await unit.send(pair(T4_B), "final", at=final_at)
        except Refused as err:
            if unit.cur is not None:
                unit.emit("trial_skip", arm="t4", n=n, gap=gap, phase=phase, reason=str(err),
                          sent=len(t["posts"]))
            unit.cur = None
            continue
        a, b = t["posts"][-2], t["posts"][-1]
        timing = {"fit": fit, "planned": round(final_at, 3), "settled_verified": settled,
                  "gap_got": round(b[0] - a[0], 2)}
        if fit["ok"]:
            mid = clock.epoch((b[0] + b[1]) / 2) + (unit.cloud.skew or 0.0)
            got = (mid - fit["tick"]) % 60
            got = got - 60 if got > 30 else got            # -30 < got <= +30
            off = ((got - phase + 30) % 60) - 30
            timing.update(phase_got=round(got, 2), phase_off=round(off, 2),
                          phase_ok=abs(off) <= 3 and unit.cloud.skew is not None)
        else:
            timing.update(phase_got=None, phase_ok=False)
        t["timing"] = timing
        unit.emit("t4_timing", **timing)
        await unit.finish(t, b[1] + WATCH_T4, window=(0, WATCH_T4), ref=-1)


# ---- phase modes ------------------------------------------------------------------
async def run_modes(unit, run):
    order = ["heat", "cool"]
    random.Random(f"{run.args.seed}:{unit.key}:modes").shuffle(order)
    for mode in order:
        if not run.admit(180 + 180 + 150 + 150 + 300 + 120):
            unit.emit("out_of_time", phase="modes", before=mode)
            return
        name = f"m-{mode}"
        seed = await unit.settle(f"{name} seed", "mode-seed",
                                 {"operationMode": "auto", "spHeat": 17.5, "spCool": 24.5}, 180)
        if seed is None or not seed["verified"]:
            unit.trial = name
            unit.emit("trial_skip", arm=f"mode-{mode}", reason="auto 17.5/24.5 was not "
                      + ("allowed" if seed is None else "verified"))
        else:
            unit.expect = AUTO + (mode,)
            try:
                enter = await unit.step(f"{name} enter", "mode-enter",
                                        {"operationMode": mode, "spHeat": 18, "spCool": 24}, 180)
                if enter is not None and enter["verified"]:
                    unit.expect = (mode,)
                    await unit.step(f"{name} only-heat", f"{mode}-only-heat", {"spHeat": 17},
                                    150, mode=mode)
                    await unit.step(f"{name} only-cool", f"{mode}-only-cool", {"spCool": 25},
                                    150, mode=mode)
                    rec = await unit.get("single-mode pair")
                    unit.emit("mode_pair", mode=(rec or {}).get("operationMode"), sp=sp(rec),
                              reported=sp(unit.reported),
                              real=(rec or {}).get("realValues", "<absent>"))
                elif enter is not None:
                    unit.emit("trial_skip", arm=f"mode-{mode}", reason=f"{mode} 18/24 not verified")
            finally:
                unit.expect = AUTO + (mode,)
        # Back to auto in one command; 17.5/24.5 coming back is the old-auto marker.
        await unit.step(f"{name} return", f"{mode}-return", dict(HOME), 300, force=True,
                        markers={"spHeat": 17.5, "spCool": 24.5})
        unit.expect = AUTO


# ---- phase hold --------------------------------------------------------------------
class HoldDetector:
    """Has the first command (X) been applied a second time? Fed with GETs only.

    A record counts once, when its updatedAt is strictly newer than every stamp seen
    before (the first being the record read just before X went out). A change of
    values under an unchanged stamp is logged and ignored. Then:
      match       both setpoints on X, realValues empty, the unit connected, on and in
                  an auto stage, and the stamp dated HOLD_MATCH_MIN s or more after
                  the X POST on our clock (the cloud's clock offset must be known, the
                  stamp must not be ahead of the read that carried it). Earlier
                  on-target reports are the command's echo and change nothing.
      off target  a setpoint is not X's, at any time after X: it stands until a match.
    decide() says when the second command may go: at a match once it is due, else at
    HOLD_CAP, else (off target and unresolved) at HOLD_CAP_OFF.
    """
    def __init__(self, target, x_mono, x_epoch, pre_stamp, note=None):
        self.target, self.x_mono, self.x_epoch = list(target), x_mono, x_epoch
        self.last, self.vals = pre_stamp, None
        self.matched, self.off = None, None     # seconds after X the GET was received
        self.note, self.events, self.polls, self.failed = note, [], 0, 0
        self.history = None                     # the pairs commanded so far, oldest first

    def say(self, event, recv, **data):
        row = {"event": event, "since": round(recv - self.x_mono, 1), **data}
        if event == "off_target" and self.history:
            row["back"] = back(self.history, data.get("sp"))
        self.events.append(row)
        if self.note is not None:
            self.note(**row)
        return event

    def feed(self, rec, recv, skew):
        if not isinstance(rec, dict):
            self.failed += 1
            return self.say("failed_poll", recv)
        self.polls += 1
        at, vals = parse(rec.get("updatedAt")), sp(rec)
        if at is None:
            return self.say("no_stamp", recv)
        if self.last is None:           # nothing to be newer than: this one is the baseline
            self.last, self.vals = at, vals
            return self.say("baseline", recv, upd=rec.get("updatedAt"), sp=vals)
        if at <= self.last:
            if self.vals is not None and vals != self.vals:
                self.vals = vals
                return self.say("same_stamp_change", recv, upd=rec.get("updatedAt"), sp=vals)
            self.vals = vals
            return "no_news"
        self.last, self.vals = at, vals
        info = {"upd": rec.get("updatedAt"), "sp": vals, "mode": rec.get("operationMode"),
                "real": rec.get("realValues", "<absent>")}
        if skew is not None:
            info["rel"] = round(at - skew - self.x_epoch, 1)
        if (rec.get("connected") is not True or rec.get("power") != 1
                or rec.get("operationMode") not in AUTO[1:]):
            return self.say("unusable", recv, **info)
        if skew is not None and info["rel"] < -1:
            return self.say("before_x", recv, **info)
        since = round(recv - self.x_mono, 1)
        if vals != self.target:
            self.off, self.matched = since, None
            return self.say("off_target", recv, **info)
        if isinstance(rec.get("realValues"), dict) and rec["realValues"]:
            return self.say("match_pending", recv, **info)
        if skew is None:
            return self.say("no_clock_offset", recv, **info)
        if at - skew > self.x_epoch + (recv - self.x_mono) + 1.0:
            return self.say("stamp_ahead_of_read", recv, **info)
        if info["rel"] < HOLD_MATCH_MIN + HOLD_SKEW_ERR:
            return self.say("early_match", recv, **info)
        self.matched, self.off = since, None
        return self.say("match", recv, **info)

    def decide(self, since, due=HOLD_DUE):
        if since < due:
            return None
        if self.matched is not None:
            return "detector"
        if since >= HOLD_CAP_OFF:
            return "cap120"
        if since >= HOLD_CAP and self.off is None:
            return "cap110"
        return None


def back(history, got):
    """How many commands back the unit last had this pair as its target: 0 is the
    newest command, 1 the one before it; None if no command of the trial asked for it."""
    for i, old in enumerate(reversed(history)):
        if list(old) == list(got or ()):
            return i
    return None


def endpoint(rec, want, pre_stamp, sent_epoch, skew, conflict=None):
    """One scoring read: correct / wrong / unknown, and why. It counts only if the
    record carries a report newer than the one read before the last send, dated
    after that send, with the unit connected, on and in an auto stage. Anything
    else is unknown, never a success."""
    out = {"state": "unknown", "sp": sp(rec), "mode": (rec or {}).get("operationMode"),
           "upd": (rec or {}).get("updatedAt"), "real": (rec or {}).get("realValues", "<absent>")}
    at = parse((rec or {}).get("updatedAt"))
    if not isinstance(rec, dict):
        why = "no read"
    elif conflict:
        why = conflict
    elif at is None or pre_stamp is None or at <= pre_stamp:
        why = "echo only: no report newer than the one before the last send"
    elif skew is None:
        why = "the cloud's clock offset is not known"
    elif at - skew <= sent_epoch:
        why = "the newest report is not dated after the last send"
    elif rec.get("connected") is not True or rec.get("power") != 1:
        why = "not connected or not on"
    elif rec.get("operationMode") not in AUTO[1:]:
        why = f"not in an auto stage ({rec.get('operationMode')})"
    elif not all(num(v) for v in out["sp"]):
        why = "no setpoints"
    else:
        out["state"] = "correct" if out["sp"] == list(want) else "wrong"
        why = None
    out["why"] = why
    return out


def outcome(ends):
    """loss: either setpoint wrong at either valid read. ok: both reads valid and right."""
    states = [e["state"] for e in ends]
    return "loss" if "wrong" in states else "ok" if set(states) == {"correct"} else "unknown"


async def endpoints(unit, want, t, history=()):
    """The two ordinary GETs after the last send, before any forced read or repair.
    Until then every new report that is not on the target is logged as a revert,
    with how many commands back its values come from."""
    clock = unit.clock
    pre, (p0, _) = unit.pre_stamp, unit.posts[-1]
    ends, reverts, seen = [], [], {"last": pre}

    def tail(rec, recv):
        at = parse((rec or {}).get("updatedAt"))
        if at is None or (seen["last"] is not None and at <= seen["last"]):
            return
        seen["last"] = at
        if sp(rec) != list(want):
            reverts.append({"since": round(recv - p0, 1), "upd": rec.get("updatedAt"),
                            "sp": sp(rec), "back": back(history, sp(rec))})
            unit.emit("hold_revert", **reverts[-1])
    unit.watch = tail
    try:
        for after in HOLD_ENDS:
            await clock.until(p0 + after)
            rec = await unit.get(f"endpoint {after}")
            conflict = ("another writer changed the unit" if "foreign_write" in unit.flags
                        else "values changed under an unchanged stamp" if unit.suspect is not None
                        else None)
            ends.append({"after": after, **endpoint(rec, want, pre, clock.epoch(p0),
                                                    unit.cloud.skew, conflict)})
            ends[-1]["back"] = back(history, ends[-1]["sp"])
    finally:
        unit.watch = None
    res = unit.score(t, unit.rec, None, (0, HOLD_ENDS[1]), ref=-1, cut=clock.mono())
    res["ends"], res["outcome"], res["reverts"] = ends, outcome(ends), reverts
    res["persistent"] = [e["state"] for e in ends] == ["wrong", "wrong"]
    if res["outcome"] != "ok":   # diagnostic only: it never changes the outcome
        res["fresh"] = unit.fresh_part(await unit.fresh("after the endpoints"), t["expect"])
    return res


def hold_order(key, seed, counts=HOLD_N, bursts=BURST_N):
    """(arm, direction) per trial: each arm half forward, half reversed, all shuffled.
    A burst arm is "burst-<arm>"; its forward ramp goes down, its reverse goes up."""
    rng = random.Random(f"{seed}:{key}:hold")
    order = [(arm, "fwd" if i % 2 == 0 else "rev")
             for arm, n in zip(HOLD_ARMS, counts, strict=True) for i in range(n)]
    order += [("burst-" + arm, "fwd" if i % 2 == 0 else "rev")
              for arm, n in zip(BURST_ARMS, bursts, strict=True) for i in range(n)]
    rng.shuffle(order)
    return order


def hold_worst(arm):
    """Seconds one trial can take."""
    if arm.startswith("burst-"):   # smart: a release at +20 s, then one more hold to +120 s
        wait = {"burst-smart": 20 + HOLD_CAP_OFF, "burst-replay": BURST_TAPS[-1] + 5}.get(
            arm, BURST_GAP.get(arm[6:], 0))
        return HOLD_DWELL + wait + HOLD_ENDS[1] + 30
    return (HOLD_DWELL + HOLD_GAP.get(arm, HOLD_CAP_OFF) + (PILOT_WINDOW if arm == "pilot" else 0)
            + HOLD_ENDS[1] + 30)


async def run_hold(unit, run):
    clock = unit.clock
    queue = [(arm, way, 1) for arm, way in hold_order(unit.key, run.args.seed, run.args.hold_n,
                                                      run.args.burst_n)]
    n = skipped = 0
    while queue:
        arm, way, attempt = queue.pop(0)
        n += 1
        if not run.admit(hold_worst(arm)):
            unit.emit("out_of_time", phase="hold", done=n - 1, left=len(queue) + 1)
            return
        name = f"h{n} {arm} {way}"
        unit.trial = name
        if arm == "pilot" and not run.admit(hold_worst(arm) + sum(hold_worst(a) for a, _, _ in queue)):
            unit.emit("trial_skip", arm="hold-pilot", n=n, direction=way,
                      reason="dropped for time: the other arms come first")
            continue
        burst = arm.startswith("burst-")
        if burst:
            cools = BURST_DOWN if way == "fwd" else BURST_DOWN[::-1]
            p, taps = (BURST_HEAT, cools[0]), [(BURST_HEAT, c) for c in cools[1:]]
        else:
            p, x, y = HOLD_FWD if way == "fwd" else HOLD_FWD[::-1]
        label = arm if burst else f"hold-{arm}"
        low, high = BURST_ROOM if burst else HOLD_ROOM

        async def skip(reason, wait=0, sent=0):
            nonlocal skipped
            unit.emit("trial_skip", arm=label, n=n, direction=way, attempt=attempt,
                      reason=reason, sent=sent, again=attempt < 2)
            unit.cur, unit.watch = None, None
            if attempt < 2:
                queue.append((arm, way, attempt + 1))
            skipped += 1
            await clock.sleep(wait)

        if skipped >= 6:
            unit.emit("unit_stopped", phase="hold", why="six trials in a row could not run")
            return
        rec = await unit.get("trial start")
        room = (rec or {}).get("roomTemp")
        if not num(room) or not low <= room <= high:
            await skip(f"the room ({room}) is outside {low}-{high} C", 120)
            continue
        # P in place for HOLD_DWELL s. If the unit already reports it, nothing is sent.
        held = unit.reported or {}
        if (sp(held) == list(p) and sp(rec) == list(p) and held.get("operationMode") in AUTO[1:]
                and unit.suspect is None):
            seeded = "held"
            await clock.sleep(HOLD_DWELL)
        else:
            seeded = "sent"
            if await unit.step(f"{name} seed", "hold-seed", pair(p), HOLD_DWELL) is None:
                unit.trial = name
                await skip("the first pair was not allowed (room margin or limits)", 120)
                continue
            unit.trial = name
        rec = await unit.get("seed check")
        held = unit.reported or {}
        if not (rec and sp(rec) == list(p) and sp(held) == list(p)
                and held.get("operationMode") in AUTO[1:] and held.get("connected") is True
                and (seeded == "held" or unit.confirmed({"operationMode": "auto", **pair(p)},
                                                        unit.posts[-1][1]))):
            await skip(f"the first pair {list(p)} was not verified after {HOLD_DWELL} s "
                       f"(reported {sp(held)}, record {sp(rec)})")
            continue
        if burst:
            t = unit.begin(arm, pair(taps[-1]), prev=pair(taps[-2]), n=n, direction=way,
                           attempt=attempt, seeded=seeded, P=list(p), taps=[c for _, c in taps],
                           stage=held.get("operationMode"))
            try:
                hold, history = await burst_trial(unit, run, arm[6:], p, taps)
            except Refused as err:
                await skip(f"a tap was not sent: {err}", 30, sent=len(t["posts"]))
                continue
            finally:
                unit.watch = None
            hold["direction"] = way
            unit.emit("hold_release", **{k: v for k, v in hold.items() if k != "events"})
            skipped = 0
            res = await endpoints(unit, taps[-1], t, history)
            res["hold"] = hold
            unit.emit("trial_end", **res)
            unit.cur = None
            continue
        t = unit.begin(f"hold-{arm}", pair(y), prev=pair(x), n=n, direction=way, attempt=attempt,
                       seeded=seeded, P=list(p), X=list(x), Y=list(y), stage=held.get("operationMode"))
        try:
            x0 = await unit.send(pair(x), "X")
        except Refused as err:
            await skip(str(err), 30)
            continue
        pre_x = unit.pre_stamp
        det = HoldDetector(x, x0, clock.epoch(x0), pre_x,
                           lambda **row: unit.emit("hold_detector", **row))
        det.history = history = [p, x]
        unit.watch = lambda rec, recv: det.feed(rec, recv, unit.cloud.skew)
        shadow, hold = {}, {"arm": arm, "direction": way, "resend": None}

        async def shadowing(det=det, x0=x0, shadow=shadow):
            # What the smart rule would do, in every arm, until Y really goes out.
            while not shadow:
                why = det.decide(clock.mono() - x0)
                if why:
                    shadow.update(reason=why, at=round(clock.mono() - x0, 1))
                await clock.sleep(0.5)
        task = asyncio.ensure_future(shadowing())
        try:
            if arm == "smart":
                while True:
                    run.gate("test", unit)
                    why = det.decide(clock.mono() - x0)
                    if why is None:
                        await clock.sleep(0.5)
                        continue

                    def still(det=det, x0=x0):   # at the moment of sending, after its own GET
                        if det.decide(clock.mono() - x0) is None:
                            raise Refused("release withdrawn: an off-target report came first")
                    try:
                        y0 = await unit.send(pair(y), "Y", extra=still)
                    except Refused as err:
                        if "withdrawn" not in str(err):
                            raise
                        unit.emit("hold_detector", event="withdrawn",
                                  since=round(clock.mono() - x0, 1))
                        continue
                    hold["release"] = det.decide(y0 - x0) or why
                    break
            else:   # on the clock, whatever the reports say
                y0 = await unit.send(pair(y), "Y", at=x0 + HOLD_GAP[arm])
                hold["release"] = "clock"
        except Refused as err:
            await skip(f"Y was not sent: {err}", 30, sent=1)
            continue
        finally:
            task.cancel()
            unit.watch = None
        gap = y0 - x0
        if not shadow:
            why = det.decide(gap)
            shadow.update(reason=why, at=round(gap, 1) if why else None)
        hold.update(
            x_utc=iso(clock.epoch(x0)), y_utc=iso(clock.epoch(y0)), gap_got=round(gap, 2),
            gap_planned=HOLD_GAP.get(arm), saved_vs_160=round(160 - gap, 1),
            on_time=arm == "smart" or abs(gap - HOLD_GAP[arm]) <= 2.0,
            shadow=dict(shadow), matched_at=det.matched, off_target_at=det.off,
            polls=det.polls, failed_polls=det.failed, pre_x_stamp=iso(pre_x),
            skew=unit.cloud.skew, events=det.events)
        unit.emit("hold_release", **{k: v for k, v in hold.items() if k != "events"})
        if arm == "pilot":
            # Send Y once more if, after a new report with Y, a new report shows X's full
            # pair by Y + PILOT_WINDOW. GETs only, each stamp newer than the one before.
            seen = {"last": unit.pre_stamp, "y": False, "x": None}

            def pilot(rec, recv, seen=seen, x=x, y=y):
                at = parse((rec or {}).get("updatedAt"))
                if at is None or (seen["last"] is not None and at <= seen["last"]):
                    return
                seen["last"] = at
                if sp(rec) == list(y):
                    seen["y"] = True
                elif sp(rec) == list(x) and seen["y"] and seen["x"] is None:
                    seen["x"] = round(recv - y0, 1)
            unit.watch = pilot
            try:
                while seen["x"] is None and clock.mono() < y0 + PILOT_WINDOW:
                    await clock.sleep(0.5)
                if seen["x"] is not None:
                    r0 = await unit.send(pair(y), "Y again")
                    hold["resend"] = {"x_back_at": seen["x"], "after_y": round(r0 - y0, 2),
                                      "utc": iso(clock.epoch(r0))}
            except Refused as err:
                hold["resend"] = {"x_back_at": seen["x"], "refused": str(err)}
            finally:
                unit.watch = None
            unit.emit("hold_pilot", y_seen=seen["y"], **(hold["resend"] or {"x_back_at": None}))
        skipped = 0
        res = await endpoints(unit, y, t, history + [y])
        res["hold"] = hold
        unit.emit("trial_end", **res)
        unit.cur = None


async def burst_trial(unit, run, arm, p, taps):
    """Four one-key spCool taps, asked for at BURST_TAPS. `replay` sends every tap when
    it is asked for, as the app does. The held arms send the first at once and then
    hold: a tap asked for during a hold replaces any tap still waiting (merged), and
    the newest one goes out when the hold on the last send ends -- smart: the
    detector's match on that send, else +110 s, +120 s while off target; fixed160 and
    flat110: on the clock. Returns the trial's `hold` record and the pairs commanded."""
    clock = unit.clock
    history, dets, sends, log, shadow = [p], [], [], [], {}

    def sent(i, s0, why):
        history.append(taps[i])
        det = HoldDetector(taps[i], s0, clock.epoch(s0), unit.pre_stamp,
                           lambda **row: unit.emit("hold_detector", cmd=len(sends) + 1, **row))
        det.history = history
        dets.append(det)
        sends.append((s0, why, i))
        unit.watch = lambda rec, recv: det.feed(rec, recv, unit.cloud.skew)
        log[i].update(sent=round(s0 - b0, 2), reason=why)

    def asked(i, now):
        log.append({"tap": i + 1, "cool": taps[i][1], "requested": round(now - b0, 2),
                    "sent": None, "merged_into": None, "reason": None})
        unit.emit("hold_tap", tap=i + 1, cool=taps[i][1], requested=log[-1]["requested"])

    if arm == "replay":
        b0 = clock.mono() + PRECHECK + 0.5
        for i, off in enumerate(BURST_TAPS):
            asked(i, b0 + off)
            sent(i, await unit.send({"spCool": taps[i][1]}, f"tap {i + 1}", at=b0 + off), "clock")
    else:
        b0, nxt, waiting = clock.mono(), 0, None
        while nxt < len(taps) or waiting is not None:
            run.gate("test", unit)
            now = clock.mono()
            while nxt < len(taps) and now >= b0 + BURST_TAPS[nxt]:
                if waiting is not None:
                    log[waiting]["merged_into"] = nxt + 1
                    unit.emit("hold_tap", tap=waiting + 1, merged_into=nxt + 1)
                asked(nxt, b0 + BURST_TAPS[nxt])   # its time on the schedule, not the loop's
                waiting, nxt = nxt, nxt + 1
            if waiting is None:
                await clock.sleep(0.2)
                continue
            det = dets[-1] if dets else None
            since = now - sends[-1][0] if sends else None
            smart = det.decide(since, due=0) if det else None
            if len(sends) == 1 and smart and not shadow:   # what the smart rule does first
                shadow.update(reason=smart, at=round(since, 1))
            if det is None:
                why = "first"
            elif arm == "smart":
                why = smart
            else:   # on the clock, once no further tap can replace the one waiting
                why = "clock" if nxt == len(taps) else None
            if why is None:
                await clock.sleep(0.2)
                continue
            command = {"spCool": taps[waiting][1]}
            if arm == "smart" and det is not None:
                def still(det=det, x0=sends[-1][0]):
                    if det.decide(clock.mono() - x0, due=0) is None:
                        raise Refused("release withdrawn: an off-target report came first")
                try:
                    s0 = await unit.send(command, f"tap {waiting + 1}", extra=still)
                except Refused as err:
                    if "withdrawn" not in str(err):
                        raise
                    unit.emit("hold_detector", event="withdrawn", cmd=len(sends),
                              since=round(clock.mono() - sends[-1][0], 1))
                    continue
                why = det.decide(s0 - sends[-1][0], due=0) or why
            elif det is not None:
                s0 = await unit.send(command, f"tap {waiting + 1}", at=sends[-1][0] + BURST_GAP[arm])
            else:
                s0 = await unit.send(command, f"tap {waiting + 1}")
            sent(waiting, s0, why)
            waiting = None
    first, last = sends[0][0], sends[-1][0]
    gap = last - first
    planned = BURST_TAPS[-1] if arm == "replay" else BURST_GAP.get(arm)
    if not shadow and len(dets) > 1:
        shadow.update(reason=sends[1][1] if arm == "smart" else None,
                      at=round(sends[1][0] - first, 1) if arm == "smart" else None)
    hold = {
        "arm": arm, "workload": "burst", "resend": None, "taps": log,
        "sends": len(sends), "merged": sum(1 for row in log if row["merged_into"]),
        "releases": [why for _, why, _ in sends[1:]], "release": sends[-1][1],
        "x_utc": iso(clock.epoch(first)), "y_utc": iso(clock.epoch(last)),
        "gap_got": round(gap, 2), "gap_planned": planned, "saved_vs_160": round(160 - gap, 1),
        "on_time": arm == "smart" or (abs(gap - planned) <= 2.0
                                      and len(sends) == (4 if arm == "replay" else 2)),
        "shadow": dict(shadow), "matched_at": dets[-2].matched if len(dets) > 1 else None,
        "off_target_at": dets[-2].off if len(dets) > 1 else None,
        "polls": sum(d.polls for d in dets), "failed_polls": sum(d.failed for d in dets),
        "skew": unit.cloud.skew,
        "events": [dict(e, cmd=i + 1) for i, d in enumerate(dets) for e in d.events]}
    if arm == "smart" and "cap120" in hold["releases"]:
        hold["release"] = "cap120"     # the slowest way out of the trial names it
    elif arm == "smart" and "cap110" in hold["releases"]:
        hold["release"] = "cap110"
    return hold, history


def ret_order(key, seed, n):
    rng = random.Random(f"{seed}:{key}:ret")
    order = [d for d in RET_DWELLS for _ in range(n)]
    rng.shuffle(order)
    return order


async def run_ret(unit, run):
    """Mode returns: auto 17.5/24.5 (180 s, verified) -> cool 17/25 -> one combined
    auto 15.5/26.5 after 60 or 300 s. Scored like a pair trial. Not a vote on the hold."""
    clock, skipped = unit.clock, 0
    home = (HOME["spHeat"], HOME["spCool"])
    unit.expect = AUTO + ("cool",)   # a refused return can leave it in cool; the next seed is auto
    try:
        for n, dwell in enumerate(ret_order(unit.key, run.args.seed, run.args.ret_n), 1):
            if not run.admit(180 + dwell + HOLD_ENDS[1] + 60):
                unit.emit("out_of_time", phase="hold", done=n - 1)
                return
            if skipped >= 6:
                unit.emit("unit_stopped", phase="hold", why="six trials in a row could not run")
                return
            name = f"r{n} ret{dwell}"
            seed = await unit.step(f"{name} seed", "ret-seed", dict(RET_SEED), 180)
            unit.trial = name
            await unit.get("seed check")
            if seed is None or not (seed["verified"] and unit.confirmed(RET_SEED, unit.posts[-1][1])):
                unit.emit("trial_skip", arm=f"ret{dwell}", n=n, reason="auto 17.5/24.5 was not "
                          + ("allowed" if seed is None else "verified after 180 s"))
                skipped += 1
                await clock.sleep(120 if seed is None else 0)
                continue
            t = unit.begin(f"ret{dwell}", pair(home), prev={"spHeat": 17, "spCool": 25}, n=n,
                           dwell=dwell, markers={"spHeat": 17.5, "spCool": 24.5})
            try:
                e0 = await unit.send(dict(RET_COOL), "enter cool")
                await clock.until(e0 + dwell - PRECHECK - 1)
                seen = unit.reported or {}
                entered = bool(seen.get("operationMode") == "cool" and sp(seen) == [17, 25]
                               and unit.top is not None
                               and unit.to_local(unit.top) > clock.epoch(e0))
                r0 = await unit.send(dict(HOME), "return", at=e0 + dwell)
            except Refused as err:
                unit.emit("trial_skip", arm=f"ret{dwell}", n=n, reason=str(err),
                          sent=len(t["posts"]))
                unit.cur = None
                skipped += 1
                await clock.sleep(30)
                continue
            skipped = 0
            res = await endpoints(unit, home, t)
            res["ret"] = {"dwell": dwell, "dwell_got": round(r0 - e0, 2), "cool_reported": entered,
                          "enter_utc": iso(clock.epoch(e0)), "return_utc": iso(clock.epoch(r0)),
                          "skew": unit.cloud.skew}
            unit.emit("trial_end", **res)
            unit.cur = None
    finally:
        unit.expect = AUTO


# ---- the run -----------------------------------------------------------------------
class Run:
    def __init__(self, args, cloud, ha, clock, log):
        self.args, self.cloud, self.ha, self.clock, self.log = args, cloud, ha, clock, log
        cloud.log = log
        if ha is not None:
            ha.log = log
        self.stop, self.why, self.cleaning = asyncio.Event(), None, False
        self.t0 = clock.mono()
        self.cutoff = self.t0 + (args.minutes - RESERVE) * 60   # no test send after this
        self.phase_end, self.phase_name = self.cutoff, "start"
        self.units, self.tasks, self.listener, self.listeners = {}, set(), None, set()
        self.status_fails, self.by_serial = 0, {}
        self.journaled, self.failsafe_id, self.failsafe_at = set(), None, None
        self.guards_off, self.bad, self.foreign_n, self.rc = [], [], 0, 0
        self.ha_ok, self.leaks = None, None

    # -- supervision -------------------------------------------------------------------
    def abort(self, why):
        if self.why is None:
            self.why = why
            self.log.emit("abort", why=why)
        self.stop.set()

    def intent(self, what, **data):
        """One line in OUT.intent.jsonl, on disk (fsync) before the write it announces.
        The supervisor recovers from this file, not from the heartbeat. Raises OSError."""
        line = json.dumps({"what": what, "pid": os.getpid(), "t": round(time.time(), 3), **data})
        with open(self.args.out + ".intent.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def gate(self, kind, unit=None):
        """Test sends stop the moment the run stops, the time is up, the unit was
        dropped, or the log or the status file can no longer be written (a run that
        cannot record what it does must not go on doing it). Restores always pass."""
        if kind == "restore":
            return
        if self.log.failed and self.why is None:
            self.abort(f"the log could not be written ({self.log.failed})")
        if self.stop.is_set():
            raise Stopped("the run is stopping")
        if self.clock.mono() > self.cutoff:
            raise Stopped("past the last moment for a test send")
        if unit is not None and (unit.dropped or not unit.eligible):
            raise Stopped(f"{unit.key} is no longer part of the run")

    def admit(self, need):
        """Is there time to start something that takes `need` seconds?"""
        return (not self.stop.is_set()
                and self.clock.mono() + need <= min(self.cutoff, self.phase_end))

    def spawn(self, coro):
        """A background task whose failure stops the run instead of vanishing."""
        async def guarded():
            try:
                await coro
            except (asyncio.CancelledError, Stopped):
                raise
            except Abort as err:
                self.abort(str(err))
            except Exception as err:  # noqa: BLE001
                self.abort(f"background task failed: {safe(err)}")
        task = asyncio.get_running_loop().create_task(guarded())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def rate_limited(self, unit):
        self.log.emit("rate_limited", unit.key, unit.trial)
        for other in self.units.values():   # the optional unit goes first
            if other.optional and other.eligible and not other.dropped:
                other.dropped, other.why_not = True, "dropped after a 429"
                self.log.emit("unit_dropped", other.key, why=other.why_not)

    def foreign(self, unit):
        self.foreign_n += 1
        if self.foreign_n >= self.args.foreign_limit:
            raise Abort(f"{unit.key}: {self.foreign_n} commands from another writer during the run")

    def active(self):
        return [u for u in self.units.values() if u.eligible and not u.dropped]

    def status(self, phase=None):
        """The heartbeat an outside supervisor reads. Written whole (temp file, then
        rename) and through the same redaction as the log. `beat` is real time."""
        self.phase_name = phase or self.phase_name
        data = self.log.redact({
            "run": self.log.run_id, "t": iso(self.clock.now()), "phase": self.phase_name,
            "stopping": self.why, "rc": self.rc, "guards_still_off": list(self.guards_off),
            "not_verified": list(self.bad), "ha_check": self.ha_ok, "leaks": self.leaks,
            "log_failed": self.log.failed, "failsafe": self.failsafe_id,
            "failsafe_fires": self.failsafe_at,
            "units": {u.key: {"trial": u.trial, "touched": u.touched,
                              "eligible": u.eligible and not u.dropped, "restored": u.restored}
                      for u in self.units.values()}})
        data.update(pid=os.getpid(), beat=time.time())
        path = self.args.out + ".status.json"
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(path + ".tmp", path)
            self.status_fails = 0
        except OSError as err:
            self.status_fails += 1
            if self.status_fails >= 3 and not self.cleaning:
                self.abort(f"the status file could not be written ({type(err).__name__})")

    async def heartbeat(self):
        while True:
            await self.clock.sleep(30)
            self.status()
            if self.log.failed and self.why is None:
                self.abort(f"the log could not be written ({self.log.failed})")
            now = self.clock.mono()
            for lis in list(self.listeners):
                if lis.closing or lis.conn is None or now - lis.up_at < 300:
                    continue
                # Per unit: GETs keep finding new reports, yet no push for THIS unit.
                silent = [u for u in lis.units
                          if sum(1 for m in u.get_new if now - m < 300) >= 3
                          and now - lis.last_push.get(u.serial, -1e9) > 300]
                if silent:
                    for unit in silent:
                        unit.flag("socket_gap")
                    self.log.emit("socket_silent", why=lis.name, gen=lis.gen,
                                  units=[u.key for u in silent], window=300)
                    lis.kick()   # connected, but it delivers nothing for them: a new one

    async def together(self, coros):
        tasks = [asyncio.ensure_future(c) for c in coros]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- preflight ---------------------------------------------------------------------
    async def discover(self, wanted, optional=()):
        """Each unit must be exactly one zone of the account, and no adapter may be
        two units. An optional unit that is not there is left out."""
        r = await self.cloud.get("/sites/")
        if r.status != 200 or not isinstance(r.body, list) or not r.body:
            raise Abort(f"the sites request answered {r.status}")
        answers, found = [("/sites/", r)], collections.defaultdict(list)
        for site in r.body:
            self.log.secret(site.get("id"), "<site-id>")
            z = await self.cloud.get(f"/sites/{site['id']}/zones")
            answers.append(("/sites/<site-id>/zones", z))
            if z.status != 200 or not isinstance(z.body, list):
                raise Abort(f"a zones request answered {z.status}")
            for zone in z.body:
                name = "".join(c for c in str(zone.get("name") or "").lower()
                               if c.isalnum() or c == " ")
                serial = (zone.get("adapter") or {}).get("deviceSerial")
                for key, words in UNITS.items():
                    if all((any(a in name for a in w) if isinstance(w, tuple) else w in name)
                           for w in words):
                        found[key].append(serial)   # one entry per zone row
        for key, serials in found.items():
            for serial in serials:
                self.log.secret(serial, key.upper())
        for path, a in answers:   # logged after the serials are known, so they get their alias
            self.log.emit("discover", path=path, status=a.status, t0=round(a.t0, 3),
                          t1=round(a.t1, 3), body=a.body)
        out = {}
        for key in list(wanted) + list(optional):
            rows = found.get(key, [])
            if len(rows) == 1 and rows[0]:
                out[key] = rows[0]
            elif key in optional:
                self.log.emit("unit_dropped", key, why=f"{len(rows)} zones match; left out")
            else:
                raise Abort(f"{key}: {len(rows)} zones match, need exactly one with an adapter")
        if len(set(out.values())) != len(out):
            raise Abort("one adapter matches two units")
        return out

    async def baseline(self, required):
        """The full state of every unit, in the cloud and in Home Assistant, and
        whether each may take part. Reads only."""
        problems = {}
        if self.ha is not None:
            for entity in (VACATION,) + GUARDS:
                r = await self.ha.state(entity)
                state = r.body.get("state") if isinstance(r.body, dict) else None
                self.log.emit("baseline", what="ha_state", entity=entity, status=r.status,
                              t0=round(r.t0, 3), t1=round(r.t1, 3), body=r.body)
                if state != "on":
                    problems[entity] = f"is {state}, expected on"
        for unit in self.units.values():
            unit.trial, why = "baseline", []
            rec = await unit.get("baseline", soft=True)
            for what in ("status", "profile"):
                try:
                    r = await self.cloud.get(f"/devices/{unit.serial}/{what}")
                    unit.emit("baseline", what=what, status=r.status, t0=round(r.t0, 3),
                              t1=round(r.t1, 3), body=r.body)
                except Exception as err:  # noqa: BLE001
                    unit.emit("baseline", what=what, status=safe(err))
            if not rec:
                why.append("no device record")
            else:
                if rec.get("connected") is not True:
                    why.append(f"connected is {rec.get('connected')}")
                if rec.get("operationMode") not in AUTO:
                    why.append(f"mode is {rec.get('operationMode')}")
                if rec.get("power") != 1:
                    why.append(f"power is {rec.get('power')}")
                if not num(rec.get("roomTemp")):
                    why.append("no room temperature")
                if sp(rec) != [HOME["spHeat"], HOME["spCool"]]:
                    why.append(f"setpoints are {sp(rec)}, not 15.5/26.5")
            if self.ha is not None:
                r = await self.ha.state(CLIMATE[unit.key])
                unit.emit("baseline", what="ha_state", status=r.status, t0=round(r.t0, 3),
                          t1=round(r.t1, 3), body=r.body)
                attrs = (r.body or {}).get("attributes", {}) if isinstance(r.body, dict) else {}
                got = ((r.body or {}).get("state") if isinstance(r.body, dict) else None,
                       attrs.get("target_temp_low"), attrs.get("target_temp_high"))
                if got != ("heat_cool",) + HOME_F:
                    why.append(f"Home Assistant shows {got}, not heat_cool 60/80")
                try:
                    d = await self.ha.diag(unit.key)
                    unit.emit("baseline", what="ha_diagnostics", status=d.status,
                              t0=round(d.t0, 3), t1=round(d.t1, 3), body=d.body)
                    data = (d.body or {}).get("device_data") if isinstance(d.body, dict) else None
                    if not isinstance(data, dict) or not data.get("updatedAt"):
                        why.append("Home Assistant diagnostics have no device record")
                except Abort as err:
                    why.append(str(err))
                except Exception as err:  # noqa: BLE001
                    why.append(f"Home Assistant diagnostics failed ({safe(err)})")
            unit.eligible, unit.why_not = not why, "; ".join(why) or None
            unit.emit("eligible", ok=unit.eligible, why=unit.why_not, optional=unit.optional,
                      room=(rec or {}).get("roomTemp"))
            if why and unit.key in required:
                problems[unit.key] = unit.why_not
        return problems

    async def guards(self, on):
        """Turn the vacation guard and the wrong-setpoints alert off (or back on),
        reading each back. Turning off: the intent is journaled first, and the stop
        flag is looked at before every attempt, the retries included."""
        for entity in (list(self.guards_off) if on else GUARDS):
            want, service = ("on", "turn_on") if on else ("off", "turn_off")
            if not on:
                if self.stop.is_set() or self.log.failed:
                    raise Stopped("stopping: the guards stay as they are")
                try:
                    self.intent("guard_off", entity=entity)
                except OSError as err:
                    raise Abort("the intent journal could not be written "
                                f"({type(err).__name__})") from None
                self.guards_off.append(entity)   # before the write: it must come back on
            ok = False
            for attempt in (1, 2, 3):
                if not on and (self.stop.is_set() or self.log.failed):
                    raise Stopped("stopping: no further attempt to turn a guard off")
                try:
                    r = await self.ha.service("automation", service, {"entity_id": entity})
                    state = None
                    for _ in range(5):
                        await self.clock.sleep(1)
                        s = await self.ha.state(entity)
                        state = s.body.get("state") if isinstance(s.body, dict) else None
                        if state == want:
                            break
                    ok = state == want
                    self.log.emit("ha_write", entity=entity, service=f"automation.{service}",
                                  status=r.status, read_back=state, ok=ok, attempt=attempt)
                except Exception as err:  # noqa: BLE001
                    self.log.emit("ha_write", entity=entity, service=f"automation.{service}",
                                  status=safe(err), ok=False, attempt=attempt)
                if ok:
                    break
                await self.clock.sleep(5)
            if ok and on:
                self.guards_off.remove(entity)
            elif not ok and on:
                self.bad.append(f"{entity} is NOT back on")
            elif not ok:
                raise Abort(f"could not turn off {entity}")

    def failsafe_config(self, zone):
        """A temporary Home Assistant automation that puts the house right by itself
        FAILSAFE_HOURS after the start, for the case that this machine sleeps or dies
        (which the supervisor on the same machine cannot cover). One time trigger,
        good for one date only; it notifies nobody."""
        import zoneinfo
        when = (datetime.datetime.now(zoneinfo.ZoneInfo(zone))
                + datetime.timedelta(hours=self.args.failsafe_hours))
        ident = "kumo_lab_failsafe_" + when.strftime("%Y%m%d%H%M%S")
        climates = [CLIMATE[k] for k in UNITS]
        return ident, when, {
            "id": ident, "alias": "Kumo lab failsafe (temporary)", "mode": "single",
            "description": "Created by kumo_lab.py; it deletes this at the end of its run. "
                           f"Fires once, at {when.isoformat(timespec='seconds')}: guards on, "
                           "thermostats to heat_cool 60/80.",
            "triggers": [{"trigger": "time", "at": when.strftime("%H:%M:%S")}],
            "conditions": [{"condition": "template", "value_template":
                            "{{ now().strftime('%Y-%m-%d') == '" + when.strftime("%Y-%m-%d") + "' }}"}],
            "actions": [
                {"action": "automation.turn_on", "target": {"entity_id": list(GUARDS)}},
                {"action": "climate.set_hvac_mode", "target": {"entity_id": climates},
                 "data": {"hvac_mode": "heat_cool"}, "continue_on_error": True},
                {"delay": {"seconds": 30}},
                {"action": "climate.set_temperature", "target": {"entity_id": climates},
                 "data": {"target_temp_low": HOME_F[0], "target_temp_high": HOME_F[1]},
                 "continue_on_error": True}]}

    async def failsafe(self, create):
        """Create the failsafe automation and read it back, or delete it and check
        that it is gone. Without it there is no run: a failure to create aborts."""
        if not create:
            if self.failsafe_id is None:
                return
            r = await self.ha.auto_delete(self.failsafe_id)
            back = await self.ha.auto_get(self.failsafe_id)
            entity = await self.ha.auto_entity(self.failsafe_id)
            gone = back.status == 404 and entity == "none"
            self.log.emit("ha_write", service="config.automation.delete", entity=self.failsafe_id,
                          status=r.status, read_back=[back.status, entity], ok=gone)
            if not gone:
                self.bad.append(f"the failsafe automation {self.failsafe_id} is NOT deleted")
            return
        zone = await self.ha.tz()
        if not zone:
            raise Abort("Home Assistant gave no time zone for the failsafe automation")
        ident, when, config = self.failsafe_config(zone)
        self.log.emit("failsafe_plan", id=ident, fires=when.isoformat(timespec="seconds"),
                      config=config)
        if self.stop.is_set():
            raise Stopped("stopping: no failsafe automation created")
        try:
            self.intent("failsafe", id=ident, fires=when.isoformat(timespec="seconds"))
        except OSError as err:
            raise Abort(f"the intent journal could not be written ({type(err).__name__})") from None
        self.failsafe_id, self.failsafe_at = ident, when.isoformat(timespec="seconds")
        r = await self.ha.auto_set(ident, config)
        back, entity = await self.ha.auto_get(ident), "none"
        for _ in range(10):
            entity = await self.ha.auto_entity(ident)
            if entity.endswith(" on"):
                break
            await self.clock.sleep(1)
        same = isinstance(back.body, dict) and all(
            back.body.get(k) == config[k] for k in ("triggers", "conditions", "actions"))
        ok = r.status == 200 and back.status == 200 and same and entity.endswith(" on")
        self.log.emit("ha_write", service="config.automation.create", entity=ident,
                      status=r.status, read_back=[back.status, same, entity], ok=ok,
                      fires=self.failsafe_at)
        if not ok:
            raise Abort("the failsafe automation could not be created and read back")

    def on_event(self, event, args, lis):
        p = args[0] if args else None
        unit = self.by_serial.get(p.get("deviceSerial")) if isinstance(p, dict) else None
        if event == "device_update" and unit is not None:
            unit.emit("push", why=lis.name, gen=lis.gen, event=event, rec=p,
                      n_args=len(args), more=self.log.shape(list(args[1:])) or None)
            unit.observe(p, "push")
        else:   # not a record of ours: structure and recognised fields, no free text
            self.log.emit("event", unit.key if unit else "-", why=lis.name, gen=lis.gen,
                          event=event, n_args=len(args), args=self.log.shape(list(args)))

    async def listen(self, minutes, units):
        """Pushes only: a GET at the start and at the end, nothing sent, no force."""
        self.status("listen")
        for unit in units:
            unit.trial = "listen"
            await unit.get("listen start", soft=True)
        self.listener = Listener(self, units, self.on_event)
        await self.listener.open()
        started = self.clock.mono()
        end = started + minutes * 60
        while self.clock.mono() < end and not self.stop.is_set():
            await self.clock.sleep(min(5, end - self.clock.mono()))
        for unit in units:
            first = next((o[3] for o in unit.obs if o[1] == "get"), None)
            rec = await unit.get("listen end", soft=True)
            stamps = sorted({o[2] for o in unit.obs if o[0] >= started and o[1] == "push" and o[2]})
            unit.emit("listen_summary", minutes=minutes,
                      pushes=sum(1 for o in unit.obs if o[0] >= started and o[1] == "push"),
                      stamps=[iso(s) for s in stamps],
                      intervals=[round(b - a, 1) for a, b in zip(stamps, stamps[1:], strict=False)],
                      tick=unit.tick(),
                      changed={k: [first.get(k), rec.get(k)] for k in WATCHED
                               if first and rec and first.get(k) != rec.get(k)})

    def start_polling(self, units):
        for unit in units:
            if unit.poller is None or unit.poller.done():
                unit.rec = None   # no comparison across a gap in the reads
                unit.poller = self.spawn(unit.poll())

    async def stop_polling(self):
        tasks = [u.poller for u in self.units.values() if u.poller is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for unit in self.units.values():
            unit.poller = None

    # -- the phases --------------------------------------------------------------------
    async def runner(self, fn, unit, index):
        try:
            await self.clock.sleep(10 * index)   # starts staggered
            if unit.optional and not unit.touched:
                # The optional unit must first show that it takes a command.
                probe = await unit.step("probe", "probe", {"spHeat": 16, "spCool": 26}, 180,
                                        force=True)
                if probe is None or not probe["verified"]:
                    unit.dropped, unit.why_not = True, "did not take the probe command"
                    unit.emit("unit_dropped", why=unit.why_not)
                    return
            if not unit.dropped:
                await fn(unit, self)
        except Stopped:
            pass

    async def phase(self, name):
        units = self.active()
        self.phase_end = self.clock.mono() + BUDGET[name] * 60 * 1.15
        self.status(name)
        self.log.emit("phase", phase=name, units=[u.key for u in units],
                      minutes=BUDGET[name], skew=self.cloud.skew)
        if name == "hacmp":
            await self.hacmp(units)
            return
        if name == "hold":   # pairs on two units, mode returns on every other one
            await self.together([self.runner(run_hold if u.key in HOLD_UNITS else run_ret, u, i)
                                 for i, u in enumerate(units)])
            return
        fn = {"ab": run_ab, "t4": run_t4, "modes": run_modes}[name]
        await self.together([self.runner(fn, u, i) for i, u in enumerate(units)])

    async def ha_sample(self, unit):
        """Home Assistant's copy of the record, once a second on a fixed schedule.
        A sampled stream of what the integration holds; not the cloud record itself."""
        due = self.clock.mono()
        while True:
            try:
                status, body, t0, t1 = await self.ha.diag(unit.key)
            except Exception as err:  # noqa: BLE001
                status, body, t0, t1 = safe(err), None, self.clock.mono(), self.clock.mono()
            data = body.get("device_data") if isinstance(body, dict) else None
            if status != 200 or not isinstance(data, dict) or not data.get("updatedAt"):
                unit.ha_fail += 1
                unit.flag("ha_diag_failed")
                unit.emit("ha_diag", status=status, failed=unit.ha_fail, body=self.log.shape(body))
                if unit.ha_fail >= 5:
                    raise Abort(f"{unit.key}: Home Assistant diagnostics failed five times")
            else:
                unit.ha_fail = 0
                unit.emit("ha_diag", status=200, t0=round(t0, 3), t1=round(t1, 3),
                          late=round(t0 - due, 2), rec=data,
                          rest={k: v for k, v in body.items() if k != "device_data"})
                unit.observe_ha(data)
            due += 1.0
            behind = self.clock.mono() - due
            if behind > 0:
                missed = int(behind) + 1
                due += missed
                unit.emit("ha_diag_gap", missed=missed)
            await self.clock.until(due)

    async def ha_trial(self, unit, cond, block, n, low, high, index):
        try:
            await self.clock.sleep(10 * index)
            unit.trial = f"ha{block}.{n} {cond}"
            target, rec = {"spHeat": f_to_c(low), "spCool": f_to_c(high)}, unit.ha_rec
            if self.clock.mono() - unit.ha_at > 5:
                rec = None
            reason = unit.check(target, rec, reported=unit.ha_reported)   # in Celsius
            self.gate("test", unit)
            if reason:
                unit.emit("trial_skip", arm=f"ha-{cond}", block=block, n=n, reason=reason)
                await self.clock.sleep(WATCH_AB)
                return
            t = unit.begin(f"ha-{cond}", target, ha=True, block=block, n=n, f=[low, high])
            unit.touched = True
            try:
                status, body, t0, t1 = await self.ha.service(
                    "climate", "set_temperature", {"entity_id": CLIMATE[unit.key],
                                                   "target_temp_low": low, "target_temp_high": high})
            except Exception as err:  # noqa: BLE001
                status, t0, t1 = safe(err), t["start"], self.clock.mono()
            t["posts"].append((t0, t1))
            unit.emit("ha_call", low=low, high=high, celsius=target, status=status,
                      t0=round(t0, 3), t1=round(t1, 3), utc0=iso(self.clock.epoch(t0)),
                      utc1=iso(self.clock.epoch(t1)))
            if status != 200:
                raise Abort(f"{unit.key}: the Home Assistant service call answered {status}")
            unit.sent(target)
            # Home Assistant's POST follows the service call by an unknown delay
            # (its send queue); 10 s are added to the 150 s watch for that.
            await self.clock.until(t1 + 160)
            s = await self.ha.state(CLIMATE[unit.key])
            unit.emit("ha_state", status=s.status, body=s.body)
            res = unit.score(t, unit.ha_rec if self.clock.mono() - unit.ha_at < 5 else None,
                             None, (10, 160))
            unit.emit("trial_end", **res)
            unit.cur = None
        except Stopped:
            pass

    async def hacmp(self, units):
        """Does a second cloud session change what Home Assistant's commands do?"""
        units = [u for u in units if not u.optional or u.touched]   # proven units only
        await self.stop_polling()
        if self.listener is not None:
            await self.listener.close()
            self.listener = None
        samplers = [self.spawn(self.ha_sample(u)) for u in units]
        try:
            await self.clock.sleep(5)
            for b in range(4):
                if not self.admit(3 * 175 + 30):
                    self.log.emit("out_of_time", phase="hacmp", done=b)
                    break
                # One condition for the whole account: with any lab socket open, no
                # unit is "Home Assistant only".
                conds = {u.key: HA_PATTERN[0][b] for u in units}
                on = [u for u in units if conds[u.key] == "on"]
                lis = None
                if on:   # one passive socket: subscribed, never polled, never forced
                    lis = Listener(self, on, self.on_event, name="passive")
                    await lis.open()
                self.log.emit("hacmp_block", block=b + 1, conds=conds)
                try:
                    await self.clock.sleep(20)
                    for n, (low, high) in enumerate(PAIRS_F, 1):
                        await self.together([
                            self.ha_trial(u, conds[u.key], b + 1, n, low, high, i)
                            for i, u in enumerate(units)])
                        if self.stop.is_set():
                            return
                finally:
                    if lis is not None:
                        await lis.close()
        finally:
            for task in samplers:
                task.cancel()
            await asyncio.gather(*samplers, return_exceptions=True)
            if not self.stop.is_set():
                self.listener = Listener(self, list(self.units.values()), self.on_event)
                await self.listener.open()
                self.start_polling(units)

    async def app(self, unit):
        """Jack changes only the cool setpoint to 25.5 in the Comfort app; nothing
        else touches the unit for 600 s."""
        clock, args = self.clock, self.args
        self.status("app: baseline")
        unit.trial = "app baseline"
        self.start_polling([unit])
        expect = dict(HOME)
        f = await unit.fresh("baseline")
        ok = (f["how"] in ("forced", "newer", "newer_by_get")
              and judge(f["rec"], expect) == "correct"
              and judge(f["followup"], expect) == "correct")
        unit.emit("app_baseline", ok=ok, how=f["how"], sp=sp(f["rec"]))
        if not ok and not await self.restore_unit(unit):
            raise Abort("the 15.5/26.5 baseline could not be verified on a newer report")
        unit.trial = "app wait"
        unit.touched = True   # from here Jack may change it: it is restored at the end
        unit.expect_foreign = True   # the app's own write is what we are here to see
        await unit.get("ready")
        base = {k: (unit.rec or {}).get(k) for k in WATCHED}   # before anything Jack does
        t = unit.begin("app", {"spCool": 25.5}, prev={"spCool": base["spCool"]})
        self.status("app: waiting for the go file")
        unit.emit("app_ready", file=os.path.basename(args.go), baseline=base)
        self.log.say(f"READY. Create the go file when Jack is about to change the app: {args.go}")
        if args.on_ready:
            args.on_ready()
        deadline, go_at, changed, other = clock.mono() + args.go_wait * 60, None, None, False
        while changed is None and not self.stop.is_set():
            now = clock.mono()
            if go_at is None and os.path.exists(args.go):
                go_at, unit.trial = now, "app"
                unit.fast_until = now + 300 + 600 + 30   # a GET every second from here
                unit.emit("app_go", file_time=iso(os.path.getmtime(args.go)))
                self.status("app: watching")
            for rec in (unit.rec, unit.reported):
                if not rec:
                    continue
                if rec.get("spCool") != base["spCool"]:
                    changed = now
                elif not other and any(rec.get(k) != base[k] for k in WATCHED):
                    other = True   # not the change asked for: logged, the watch goes on
                    unit.emit("app_other_change", now={k: rec.get(k) for k in WATCHED}, was=base)
            if changed is None and ((go_at is None and now > deadline)
                                    or (go_at is not None and now > go_at + 300)):
                break
            await clock.sleep(0.5)
        if go_at is None and changed is None:
            unit.emit("app_no_go", waited_min=args.go_wait)
            unit.cur = None
            return
        unit.emit("app_change_seen" if changed else "app_no_change_seen",
                  now={k: (unit.rec or {}).get(k) for k in WATCHED}, was=base,
                  before_go=go_at is None, source="unknown (no write-side evidence)")
        zero = changed or clock.mono()
        t["posts"].append((zero, zero))   # the reference time of the watch, not a POST
        await clock.until(zero + 600)
        if self.stop.is_set():
            return
        end = await unit.get("end of watch")
        res = unit.score(t, end, None, (10, 600), cut=clock.mono())
        res["fresh"] = unit.fresh_part(await unit.fresh("end of watch"), t["expect"])
        unit.emit("trial_end", **res)
        unit.cur = None

    # -- the end -----------------------------------------------------------------------
    async def restore_unit(self, unit):
        """heat_cool 15.5/26.5, verified on a report newer than the send: mode, power
        and both setpoints, 180 s after it. Sent once more if that fails."""
        unit.trial, unit.cur = "restore", None
        expect = dict(HOME)
        for attempt in (1, 2):
            since = self.clock.mono()
            try:
                await unit.send(dict(HOME), f"restore {attempt}", kind="restore")
                since = unit.posts[-1][1]
            except Exception as err:  # noqa: BLE001
                unit.emit("restore_send_failed", attempt=attempt, error=safe(err))
            await self.clock.sleep(RESTORE_WAIT)
            rec = await unit.get("restore check", soft=True)
            after = lambda since=since: (  # noqa: E731
                unit.top is not None and unit.to_local(unit.top) > self.clock.epoch(since) + 1)
            if not after():   # no report since the send: ask the adapter for one
                await unit.fresh("restore check", soft=True)
                rec = await unit.get("restore check", soft=True)
            newer = after()
            ok = bool(unit.confirmed(expect, since) and judge(rec, expect) == "correct"
                      and rec.get("power") == 1 and rec.get("connected") is True)
            unit.emit("restore_check", attempt=attempt, ok=ok, newer_report=newer,
                      reported=sp(unit.reported), reported_mode=(unit.reported or {}).get(
                          "operationMode"), record=sp(rec),
                      record_mode=(rec or {}).get("operationMode"),
                      connected=[(unit.reported or {}).get("connected"),
                                 (rec or {}).get("connected")],
                      real=(rec or {}).get("realValues", "<absent>"))
            if ok:
                unit.restored = True
                return True
        unit.restored = False
        return False

    async def ha_check(self):
        """Home Assistant's REST API must show every unit on heat_cool 60/80."""
        must = {k for k, u in self.units.items() if u.touched or u.eligible}
        pending, end = set(self.units), self.clock.mono() + 300
        while True:
            for key in sorted(pending):
                r = await self.ha.state(CLIMATE[key])
                attrs = (r.body or {}).get("attributes", {}) if isinstance(r.body, dict) else {}
                got = ((r.body or {}).get("state") if isinstance(r.body, dict) else None,
                       attrs.get("target_temp_low"), attrs.get("target_temp_high"))
                done = got == ("heat_cool",) + HOME_F
                if done or self.clock.mono() > end:
                    self.log.emit("ha_check", key, ok=done, state=got[0], low=got[1], high=got[2],
                                  required=key in must)
                    pending.discard(key)
                    if not done and key in must:
                        self.bad.append(f"Home Assistant shows {key} at {got}")
            if not pending:
                break
            await self.clock.sleep(10)
        self.ha_ok = not any("Home Assistant shows" in b for b in self.bad)

    async def cleanup_step(self, name, coro, seconds):
        try:
            return await asyncio.wait_for(coro, seconds / self.clock.scale)
        except Exception as err:  # noqa: BLE001  (every step runs, whatever the last did)
            self.log.emit("cleanup_failed", step=name, error=safe(err))
            self.bad.append(f"cleanup step failed: {name}")
            return None

    async def cleanup(self):
        """Runs on every way out. Each step is on its own: one failing does not skip
        the next. Signals only set the stop flag, so they cannot interrupt this."""
        self.cleaning = True
        self.stop.set()
        self.status("cleanup")

        async def stop_tasks():
            tasks = list(self.tasks)
            for lis in self.listeners:
                if lis.task in tasks:
                    tasks.remove(lis.task)   # keep logging pushes while restoring
            if getattr(self, "beat", None) in tasks:
                tasks.remove(self.beat)      # the supervisor must see the restore is alive
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.cleanup_step("stop tasks", stop_tasks(), 60)
        touched = [u for u in self.units.values() if u.touched]
        if touched:
            self.status("restore")
            await asyncio.gather(*[self.cleanup_step(f"restore {u.key}", self.restore_unit(u), 900)
                                   for u in touched])
            for unit in touched:
                if unit.restored is not True:
                    self.bad.append(f"{unit.key} is NOT verified on heat_cool 15.5/26.5")
        if self.guards_off:
            self.status("guards on")
            await self.cleanup_step("guards on", self.guards(True), 180)
            for entity in self.guards_off:
                if not any(entity in b for b in self.bad):
                    self.bad.append(f"{entity} is NOT back on")
        if self.ha is not None and (touched or self.args.mode == "restore"):
            self.status("home assistant check")
            await self.cleanup_step("home assistant check", self.ha_check(), 400)
        if self.args.mode == "restore" and self.args.apply and self.why and not touched:
            self.bad.append(f"the restore did not run ({self.why})")
        if self.failsafe_id is not None:
            if self.bad:   # something is not verified: the failsafe stays and will fire
                self.log.emit("failsafe_kept", id=self.failsafe_id, fires=self.failsafe_at)
                self.bad.append(f"the failsafe automation {self.failsafe_id} is left in place "
                                f"and fires at {self.failsafe_at}")
            else:
                self.status("failsafe off")
                await self.cleanup_step("delete failsafe", self.failsafe(False), 120)
        for lis in list(self.listeners):
            await self.cleanup_step("close listener", lis.close(), 30)
        await self.cleanup_step("close cloud", self.cloud.close(), 30)
        if self.ha is not None:
            await self.cleanup_step("close home assistant", self.ha.close(), 30)
        if self.log.failed:
            self.bad.append(f"the log could not be written ({self.log.failed}): the record "
                            "of this run is incomplete")
        try:
            self.leaks = self.log.leaks([self.args.out + ".status.json"])
        except Exception as err:  # noqa: BLE001
            self.leaks = None
            self.bad.append(f"the output files could not be checked for leaks ({safe(err)})")
        if self.leaks:
            self.bad.append(f"{self.leaks} unredacted values in the output files")
        if getattr(self, "beat", None) is not None:
            self.beat.cancel()
        self.rc = 3 if self.bad else 2 if self.why else 0
        self.log.emit("end", rc=self.rc, stopped=self.why, not_verified=self.bad,
                      restored={u.key: u.restored for u in touched}, leaks=self.leaks)
        self.status("done")
        try:
            self.intent("end", rc=self.rc)
        except OSError:
            pass   # without this line the supervisor treats the run as not finished
        for line in self.bad:
            self.log.say(f"NOT VERIFIED: {line}")
        self.log.say(f"finished, exit code {self.rc}"
                     + (f" (stopped: {self.why})" if self.why else ""))

    # -- the whole run -----------------------------------------------------------------
    async def body(self):
        args = self.args
        await self.cloud.open()
        if self.ha is not None:
            await self.ha.open()
        wanted = [k for k in args.units if k]
        optional = [k for k in args.optional if k and k not in wanted]
        if args.mode == "app":
            wanted, optional = ["second_floor"], []
        serials = await self.discover(wanted, optional)
        optional = [k for k in optional if k in serials]
        self.log.emit("start", mode=args.mode, units=wanted, optional=optional, seed=args.seed,
                      minutes=args.minutes, apply=args.apply, phases=args.phases)
        if args.apply and args.mode in ("run", "app"):
            try:
                self.intent("start", mode=args.mode, units=wanted + optional)
            except OSError as err:
                raise Abort(f"the intent journal could not be written ({type(err).__name__})") from None
        self.units = {k: Unit(k, s, self) for k, s in serials.items()}
        self.by_serial = {u.serial: u for u in self.units.values()}
        for key in optional:
            self.units[key].optional = True
        self.beat = self.spawn(self.heartbeat())   # runs on through the restore
        self.status("preflight")
        if args.mode == "listen":
            await self.listen(args.minutes, list(self.units.values()))
            return
        if args.mode == "restore":
            await self.baseline([])
            if not args.apply:   # before any bookkeeping that the cleanup acts on
                self.log.say("DRY RUN (no --apply). Nothing was sent or changed. With --apply: "
                             f"heat_cool 15.5/26.5 to {list(self.units)}, verified; then "
                             f"automation.turn_on for {list(GUARDS)}, read back.")
                return
            for unit in self.units.values():
                unit.touched = True          # cleanup restores every unit named
            self.guards_off = list(GUARDS)   # and turns both automations on
            return
        problems = await self.baseline(wanted)
        if problems:
            raise Abort("preflight: " + "; ".join(f"{k}: {v}" for k, v in problems.items())
                        + " -- nothing was sent or changed")
        if not args.apply:
            self.log.say("DRY RUN (no --apply). Nothing was sent or changed. With --apply:")
            for entity in GUARDS:
                self.log.say(f"  Home Assistant: automation.turn_off {entity}, read back; "
                             "turned on again at the end, read back")
            self.log.say(f"  units under test: {[u.key for u in self.active()]}; "
                         f"not eligible: {[(u.key, u.why_not) for u in self.units.values() if not u.eligible]}")
            zone = await self.ha.tz() if self.ha is not None else None
            if zone:
                ident, when, config = self.failsafe_config(zone)
                self.log.emit("failsafe_plan", id=ident, fires=when.isoformat(timespec="seconds"),
                              config=config, dry_run=True)
                self.log.say(f"  Home Assistant: temporary automation {ident}, created after the "
                             f"guards go off, read back; fires once at "
                             f"{when.isoformat(timespec='seconds')} (guards on, thermostats "
                             "heat_cool 60/80); deleted at the end if all is verified")
            self.log.say(f"  then: listen {args.listen_min} min, "
                         + (f"phases {args.phases}" if args.mode == "run" else "the app trial")
                         + ", restore heat_cool 15.5/26.5, check 60/80 in Home Assistant")
            return
        await self.listen(args.listen_min, list(self.units.values()))
        # The second look: the listen took minutes. Vacation mode, both automations
        # and every unit's baseline are read again; any drift stops the run here,
        # before a guard is touched.
        self.status("preflight, second look")
        problems = await self.baseline(wanted)
        if problems or self.stop.is_set():
            raise Abort("preflight, second look: " + "; ".join(
                f"{k}: {v}" for k, v in problems.items()) + " -- nothing was sent or changed")
        self.status("guards off")
        await self.guards(False)
        self.status("failsafe on")
        await self.failsafe(True)
        if args.mode == "app":
            await self.app(self.units["second_floor"])
            return
        self.start_polling(self.active())
        for name in args.phases:
            self.phase_end = self.cutoff
            if self.stop.is_set() or not self.admit(600):
                self.log.emit("out_of_time", phase=name, skipped=True)
                continue
            await self.phase(name)


async def live(args, cloud, ha, clock, run_id):
    log = Log(args.out, clock, run_id, quiet=args.quiet)
    run = Run(args, cloud, ha, clock, log)
    loop = asyncio.get_running_loop()

    def on_signal(name):
        if run.cleaning:
            log.emit("signal_ignored", signal=name)   # the restore is not interruptible
        else:
            run.abort(f"signal {name}")
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, on_signal, sig.name)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_, n=sig.name: loop.call_soon_threadsafe(on_signal, n))
    if getattr(args, "on_run", None):
        args.on_run(run)
    work = asyncio.ensure_future(run.body())
    stopper = asyncio.ensure_future(run.stop.wait())

    async def uninterrupted(task):
        """Wait for `task` to end, whoever cancels us meanwhile."""
        while not task.done():
            try:
                await asyncio.shield(asyncio.wait([task]))
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()   # taken note of; the restore goes on
                if not run.cleaning and run.why is None:
                    run.abort("the run task was cancelled")
    try:
        await asyncio.wait([work, stopper], return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        asyncio.current_task().uncancel()
        run.abort("the run task was cancelled")
    finally:
        stopper.cancel()
        if not work.done():
            work.cancel()   # every test task ends here, before anything is restored
        await uninterrupted(work)
        if not work.cancelled():
            err = work.exception()
            if isinstance(err, Abort):
                run.abort(str(err))
            elif err is not None and not isinstance(err, Stopped):
                run.abort(f"unexpected error: {safe(err)}")
        await uninterrupted(asyncio.ensure_future(run.cleanup()))
    return run


async def guards_only(args, ha, clock, run_id):
    """`guards`: both automations on, read back. Talks to Home Assistant only, so it
    works when the cloud does not. Exit code 0 only if both read back as on."""
    log = Log(args.out, clock, run_id, quiet=args.quiet)
    run = Run(args, types.SimpleNamespace(log=None), ha, clock, log)
    await ha.open()
    try:
        if not args.apply:
            for entity in GUARDS:
                r = await ha.state(entity)
                log.say(f"DRY RUN (no --apply): {entity} is "
                        f"{r.body.get('state') if isinstance(r.body, dict) else r.status}")
            return 0
        run.guards_off = list(GUARDS)
        await run.guards(True)
        final = {}
        for entity in GUARDS:
            r = await ha.state(entity)
            final[entity] = r.body.get("state") if isinstance(r.body, dict) else None
        ok = not run.guards_off and all(v == "on" for v in final.values())
        log.emit("end", rc=0 if ok else 3, guards=final)
        run.rc = 0 if ok else 3
        run.status("done")
        log.say(f"guards: {final}, exit code {run.rc}")
        return run.rc
    finally:
        await ha.close()


# ---- offline: the plan, the power, the selftest ----------------------------------
def binom(n, k, p):
    return math.comb(n, k) * p ** k * (1 - p) ** (n - k)


def fisher(a, n1, b, n2):
    """One-sided p that arm 2 (b of n2) is this much below arm 1 (a of n1)."""
    total, k = n1 + n2, a + b
    return sum(math.comb(n2, x) * math.comb(n1, k - x) for x in range(b + 1)
               if 0 <= k - x <= n1) / math.comb(total, k)


def power(n, p1, p2, alpha=0.05):
    return sum(binom(n, a, p1) * binom(n, b, p2)
               for a in range(n + 1) for b in range(n + 1)
               if a > b and fisher(a, n, b, n) < alpha)


def plan_hold(args):
    units = args.units + [u for u in args.optional if u not in args.units]
    worst = {}
    for key in units:
        if key in HOLD_UNITS:
            order = hold_order(key, args.seed, args.hold_n, args.burst_n)
            arms = collections.Counter(order)
            print(f"{key} hold ({len(order)} trials). Pairs: " + ", ".join(
                f"{arm} {arms[arm, 'fwd']} fwd + {arms[arm, 'rev']} rev" for arm in HOLD_ARMS
                if arms[arm, "fwd"] + arms[arm, "rev"]))
            print("   bursts (spCool taps, heat held at 15.5): " + ", ".join(
                f"{arm} {arms['burst-' + arm, 'fwd']} down + {arms['burst-' + arm, 'rev']} up"
                for arm in BURST_ARMS))
            print("   order: " + " ".join(f"{a}/{w}" for a, w in order))
            smart = HOLD_DWELL + 80 + HOLD_ENDS[1] + 20   # a release at about +80 s
            expect = sum(smart if a in ("smart", "burst-smart") else hold_worst(a) - 10
                         for a, _ in order) / 60
            worst[key] = sum(hold_worst(a) for a, _ in order) / 60 + (3.5 if key in args.optional else 0)
            print(f"   minutes: about {expect:.0f} expected, {worst[key]:.0f} if every smart trial "
                  f"waits to +{HOLD_CAP_OFF} s"
                  + (" (with the probe an optional unit makes first)" if key in args.optional else ""))
        else:
            order = ret_order(key, args.seed, args.ret_n)
            worst[key] = sum(180 + d + HOLD_ENDS[1] + 20 for d in order) / 60
            print(f"{key} hold ({len(order)} mode returns): " + ", ".join(
                f"{order.count(d)} after {d} s in cool" for d in RET_DWELLS))
            print("   order: " + " ".join(str(d) for d in order))
            print(f"   minutes: {worst[key]:.0f}")
    print(f"  pair trial: first pair held {HOLD_DWELL} s -> X -> Y (due at X+{HOLD_DUE} s) -> GET at "
          f"Y+{HOLD_ENDS[0]} and Y+{HOLD_ENDS[1]} s. smart: Y at the first GET with a newer stamp, "
          f"dated {HOLD_MATCH_MIN} s or more after X, on X's pair; else +{HOLD_CAP} s; +{HOLD_CAP_OFF} s "
          "while an off-target report is unresolved")
    print(f"  burst trial: cool {BURST_DOWN[0]} (or {BURST_DOWN[-1]}) held {HOLD_DWELL} s -> taps "
          f"{'/'.join(map(str, BURST_DOWN[1:]))} (or {'/'.join(map(str, BURST_DOWN[-2::-1]))}) asked for at "
          f"+{'/'.join(map(str, BURST_TAPS))} s -> the same two GETs. replay sends all four; a held arm "
          "sends the first, merges the taps still waiting and sends the newest when its hold ends")
    return max(worst.values()) if worst else 0


def plan(args):
    if "hold" in args.phases:
        hold_minutes = plan_hold(args)
    for key in args.units:
        if not {"ab", "t4"} & set(args.phases):
            break
        order = ab_order(key, args.seed, args.blocks)
        print(f"{key} ab ({len(order)} trials): {' '.join(order)}")
        t4 = t4_order(key, args.seed, args.rounds)
        print(f"{key} t4 ({len(t4)} trials): " + " ".join(f"{g}/{p:+d}" for g, p in t4))
    est = {"preflight (baseline, 10 min listen, guards off)": 15,
           "ab": args.blocks * 6 * (WATCH_AB + 12) / 60,
           "t4": args.rounds * (9 * (RESET_T4 + 30 + 30 + WATCH_T4 + 15)
                                + RESET_T4 + SETTLED_GAP + 30 + WATCH_T4 + 15) / 60,
           "hacmp": (4 * (3 * 175 + 25) + 10) / 60,
           "modes": 2 * (180 + 180 + 150 + 150 + 300 + 40) / 60,
           "hold": hold_minutes if "hold" in args.phases else 0,
           "restore, guards on, Home Assistant check": 15}
    print("time plan, minutes (expected / budget; a phase stops admitting trials at "
          "budget x 1.15):")
    est = {k: v for k, v in est.items() if k not in BUDGET or k in args.phases}
    for name, minutes in est.items():
        print(f"  {name}: {minutes:.0f}" + (f" / {BUDGET[name]}" if name in BUDGET else ""))
    print(f"  total expected {sum(est.values()):.0f} min = {sum(est.values()) / 60:.1f} h; "
          f"no test send after minute {args.minutes - RESERVE:.0f} of {args.minutes:.0f}")
    print(f"  the failsafe automation fires at minute {args.failsafe_hours * 60:.0f}")
    if "ab" not in args.phases:
        return
    n = 2 * args.blocks * len(args.units)
    print(f"S and D: {n} trials each over {len(args.units)} units. Power, one-sided Fisher "
          "exact, alpha 0.05 (descriptive: analyze.py uses a permutation test within "
          "unit and block):")
    for label, p1, p2 in (("ended stale, 7/79 vs none", 7 / 79, 0.0),
                          ("ended stale, 7/79 vs half", 7 / 79, 3.5 / 79),
                          ("a bounce, 29/37 vs none", 29 / 37, 0.0),
                          ("a bounce, 29/37 vs half", 29 / 37, 14.5 / 37)):
        print(f"  {label}: " + ", ".join(f"n={m} {power(m, p1, p2):.2f}" for m in (20, n, 60)))


def namespace(args, **over):
    base = dict(vars(args))
    base.update(quiet=True, apply=True, on_ready=None, on_run=None, on_task=None)
    base.update(over)
    return argparse.Namespace(**base)


def read_lines(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def selftest(args):
    """Every phase and every way out, against the simulated cloud and Home Assistant."""
    failures, stamp = [], datetime.datetime.now().strftime("%H%M%S")

    def scenario(name, expect_rc, setup=None, check=None, **over):
        clock = Clock(scale=200)
        cloud = FakeCloud(clock, random.Random(7))
        ha = FakeHA(cloud, clock)
        sub = namespace(args, out=f"{args.out}-{name}", **over)
        if setup:
            setup(cloud, ha, sub, clock)
        started = time.monotonic()
        run = asyncio.run(live(sub, cloud, ha, clock, f"selftest-{stamp}-{name}"))
        rows = read_lines(run.log.paths[0])
        kinds = collections.Counter(r["kind"] for r in rows)
        problems = []
        if run.rc != expect_rc:
            problems.append(f"exit code {run.rc}, expected {expect_rc}")
        if not os.path.exists(sub.out + ".status.json") or os.path.exists(
                sub.out + ".status.json.tmp"):
            problems.append("no whole status file at the end")
        if cloud.violations:
            problems.append(f"sends outside the limits or margin: {cloud.violations[:3]}")
        if run.leaks:
            problems.append(f"{run.leaks} leaked values")
        raw = open(run.log.paths[0], encoding="utf-8").read() + open(
            run.log.paths[1], encoding="utf-8").read()
        for needle in ("SERIAL", "USER-ID", "uuid-", "SN0000", "HA-TOKEN", "aa:bb:cc", "eyJhbGci",
                       "The House", "site-1", "Second Floor"):
            if needle in raw:
                problems.append(f"'{needle}' reached the output")
        if expect_rc != 3:
            if any(ha.states[g] != "on" for g in GUARDS):
                problems.append(f"guards not on at the end: {ha.states}")
            for serial, rec in cloud.recs.items():
                touched = any(s == serial for s, _ in cloud.sends)
                if touched and (rec["spHeat"], rec["spCool"]) != (15.5, 26.5):
                    problems.append(f"{serial} ended on {rec['spHeat']}/{rec['spCool']}")
                if touched and rec["operationMode"] not in AUTO:
                    problems.append(f"{serial} ended in {rec['operationMode']}")
        if check:
            problems += check(run, cloud, ha, rows, kinds) or []
        ends = [r for r in rows if r["kind"] == "trial_end"]
        print(f"  {name}: rc {run.rc}, {len(cloud.sends)} sends, {len(ends)} trials, "
              f"{kinds['trial_skip']} skipped, {kinds['get']} GETs, {kinds['push']} pushes, "
              f"{time.monotonic() - started:.0f} s"
              + (f" -- FAILED: {problems}" if problems else " -- ok"))
        failures.extend(f"{name}: {p}" for p in problems)
        return rows

    def full_check(run, cloud, ha, rows, kinds):
        out = []
        arms = collections.Counter(r["arm"] for r in rows if r["kind"] == "trial_end")
        for arm in ("S", "D", "A", "I", "t4", "t4-reset", "ha-on", "ha-off", "heat-return",
                    "cool-return", "heat-only-heat", "cool-only-cool", "probe"):
            if not arms[arm]:
                out.append(f"no {arm} trial finished")
        timing = [r for r in rows if r["kind"] == "t4_timing"]
        good = sum(1 for r in timing if r.get("phase_ok"))
        print(f"    arms {dict(arms)}; t4 phase on target in {good} of {len(timing)}; "
              f"bounces in {sum(1 for r in rows if r['kind'] == 'trial_end' and r['bounce'])}, "
              f"persistent losses {sum(1 for r in rows if r.get('loss') == 'persistent')}")
        if not timing or not good:
            out.append("no t4 trial hit its phase")
        if not any(r["kind"] == "ha_write" and r["service"].endswith("turn_off") for r in rows):
            out.append("guards were not turned off")
        if sum(1 for w in ha.writes if w[0] == "automation") != 4:
            out.append(f"expected 4 automation writes, got {ha.writes}")
        if kinds["socket_up"] < 1:
            out.append("the dropped socket did not come back")
        if not any(r["kind"] == "socket_subscribe" and r.get("gen", 0) >= 2 for r in rows):
            out.append("no re-subscribe after the reconnect")
        return out

    def drop_socket(cloud, ha, sub, clock):
        async def dropper():
            await clock.sleep(400)
            for conn in list(cloud.conns):
                await conn.disconnect()
        orig = cloud.open

        async def opened():
            await orig()
            cloud.later(dropper())
        cloud.open = opened
    print("selftest (simulated cloud and Home Assistant, time x200):")
    scenario("full", 0, setup=drop_socket, check=full_check, mode="run",
             units=["second_floor", "primary_bedroom"], optional=["living_kitchen"],
             blocks=1, rounds=1, listen_min=3, minutes=540, phases=["ab", "t4", "hacmp", "modes"])

    def hold_check(run, cloud, ha, rows, kinds):
        out = []
        ends = [r for r in rows if r["kind"] == "trial_end"]
        arms = collections.Counter(r["arm"] for r in ends)
        for arm in (["hold-" + a for a in HOLD_ARMS] + ["burst-" + a for a in BURST_ARMS]
                    + ["hold-seed", "ret60", "ret300"]):
            if not arms[arm]:
                out.append(f"no {arm} trial finished")
        both = [r for r in ends if r.get("hold")]
        pairs = [r for r in both if r["arm"].startswith("hold-")]
        for r in both:
            h = r["hold"]
            if r["arm"].startswith("burst-"):
                taps, kind = h["taps"], r["arm"][6:]
                if len(taps) != 4 or taps[0]["sent"] is None or taps[3]["sent"] is None:
                    out.append(f"{r['trial']}: taps {taps}")
                    continue
                if abs(taps[1]["requested"] - taps[0]["requested"] - 2.2) > 0.5:
                    out.append(f"{r['trial']}: tap 2 asked for at {taps[1]['requested']}")
                if kind == "replay" and (h["sends"] != 4 or h["merged"]
                                         or abs(taps[3]["sent"] - taps[2]["sent"] - 1.2) > 1.0):
                    out.append(f"{r['trial']}: a replay must send all four taps: {taps}")
                if kind in BURST_GAP and (h["sends"] != 2 or h["merged"] != 2
                                          or abs(h["gap_got"] - BURST_GAP[kind]) > 3):
                    out.append(f"{r['trial']}: {h['sends']} sends, {h['merged']} merged, gap {h['gap_got']}")
                if kind == "smart":
                    if h["sends"] + h["merged"] != 4 or not 2 <= h["sends"] <= 3:
                        out.append(f"{r['trial']}: {h['sends']} sends, {h['merged']} merged")
                    held = [t["sent"] for t in taps if t["sent"] is not None]
                    if min(b - a for a, b in zip(held, held[1:], strict=False)) < HOLD_MATCH_MIN:
                        out.append(f"{r['trial']}: a held tap went out early: {held}")
                    if any(w not in ("detector", "cap110", "cap120") for w in h["releases"]):
                        out.append(f"{r['trial']}: releases {h['releases']}")
                if any(e["state"] == "wrong" and e["back"] is None for e in r["ends"]):
                    out.append(f"{r['trial']}: a wrong read with no revert depth")
                if len(r["ends"]) != 2 or r["outcome"] not in ("ok", "loss", "unknown"):
                    out.append(f"{r['trial']}: not scored")
                continue
            if h["gap_got"] < HOLD_DUE - 1:
                out.append(f"{r['trial']}: Y went out {h['gap_got']} s after X")
            if r["arm"] == "hold-smart":
                if h["release"] not in ("detector", "cap110", "cap120"):
                    out.append(f"{r['trial']}: release {h['release']}")
                if h["release"] == "detector" and not any(e["event"] == "match" for e in h["events"]):
                    out.append(f"{r['trial']}: a detector release without a match")
                if h["release"] == "cap110" and (h["gap_got"] < HOLD_CAP or h["off_target_at"]):
                    out.append(f"{r['trial']}: cap110 at {h['gap_got']} s, off target {h['off_target_at']}")
                if h["release"] == "cap120" and h["gap_got"] < HOLD_CAP_OFF:
                    out.append(f"{r['trial']}: cap120 at {h['gap_got']} s")
            elif abs(h["gap_got"] - h["gap_planned"]) > 3:
                out.append(f"{r['trial']}: gap {h['gap_got']}, planned {h['gap_planned']}")
            if len(r["ends"]) != 2 or r["outcome"] not in ("ok", "loss", "unknown"):
                out.append(f"{r['trial']}: not scored")
        if any(r["unit"] not in HOLD_UNITS for r in pairs):
            out.append("a pair trial ran on a unit that is not in HOLD_UNITS")
        if any(r.get("ret") and r["unit"] in HOLD_UNITS for r in ends):
            out.append("a mode return ran on a pair unit")
        if any(r["kind"] == "hold_detector" and r["event"] == "match" and r.get("rel", 0) < HOLD_MATCH_MIN
               for r in rows):
            out.append("a match dated before +15 s")
        why = collections.Counter(r["hold"]["release"] for r in pairs if r["arm"] == "hold-smart")
        res = collections.Counter(r["outcome"] for r in pairs)
        verdicts = [analyze.hold_rule(both, kind)[1].split(":")[0] for kind in ("pair", "burst")]
        bursts = collections.Counter((r["arm"][6:], r["hold"]["sends"], r["outcome"])
                                     for r in both if r["arm"].startswith("burst-"))
        print(f"    arms {dict(arms)}; smart releases {dict(why)}; pair outcomes {dict(res)}; bursts "
              f"(arm, sends, outcome) {dict(bursts)}; mode returns "
              f"{dict(collections.Counter(r['outcome'] for r in ends if r.get('ret')))}; rules: {verdicts}")
        if set(why) != {"detector", "cap110", "cap120"}:
            out.append(f"the smart arm did not take all three ways out: {dict(why)}")
        return out

    def hold_setup(cloud, ha, sub, clock):
        # Second Floor: X (17/25) always comes back stale and stays (off target: +120 s).
        # Living/Kitchen: no report of its own; X is stale then fixed (a match) every
        # second time, and silent otherwise (+110 s).
        cloud.no_tick, turn = {"SERIAL2"}, [0]

        def script(serial, commands):
            if serial == "SERIAL1":   # Primary Bedroom: its seed always takes
                return (False, False) if commands.get("spHeat") == 17.5 else None
            if (commands.get("spHeat"), commands.get("spCool")) != (17, 25):
                return (False, False) if serial == "SERIAL2" else None
            if serial == "SERIAL0":
                return True, True
            if serial == "SERIAL2":
                turn[0] += 1
                return turn[0] % 2 == 1, False
            return None
        cloud.script = script
    import analyze
    scenario("hold", 0, setup=hold_setup, check=hold_check, mode="run", listen_min=1, minutes=540, phases=["hold"],
             units=["second_floor", "living_kitchen", "primary_bedroom"], optional=[],
             hold_n=[6, 2, 2, 2, 2], burst_n=[4, 2, 2, 2], ret_n=1)

    def no_writes(run, cloud, ha, rows, kinds):
        return ([f"a dry run sent {len(cloud.sends)} commands"] if cloud.sends else []) + (
            [f"a dry run wrote to Home Assistant: {ha.writes}"] if ha.writes else [])
    scenario("dry", 0, check=no_writes, mode="run", apply=False, units=["second_floor"],
             optional=[], phases=["ab"])

    def vacation_off(cloud, ha, sub, clock):
        ha.states[VACATION] = "off"

    def refused(run, cloud, ha, rows, kinds):
        return no_writes(run, cloud, ha, rows, kinds) + (
            [] if "preflight" in (run.why or "") else ["no preflight abort"])
    scenario("vacation-off", 2, setup=vacation_off, check=refused, mode="run",
             units=["second_floor"], optional=[], phases=["ab"])

    def fail_third(cloud, ha, sub, clock):
        cloud.fail_send["SERIAL0"] = 3
    scenario("send-fails", 2, setup=fail_third, mode="run", blocks=1, listen_min=1,
             check=lambda run, *_: [] if "send-command answered 500" in (run.why or "")
             else [f"stopped for: {run.why}"],
             units=["second_floor", "primary_bedroom"], optional=[], phases=["ab"])

    def interrupt_twice(cloud, ha, sub, clock):
        async def killer():
            await clock.sleep(700)
            os.kill(os.getpid(), signal.SIGINT)
            await clock.sleep(60)             # the second one lands during the restore
            os.kill(os.getpid(), signal.SIGINT)
        orig = cloud.open

        async def opened():
            await orig()
            cloud.later(killer())
        cloud.open = opened
    scenario("ctrl-c-twice", 2, setup=interrupt_twice, mode="run", blocks=2, listen_min=1,
             check=lambda run, c, h, rows, kinds: [] if kinds["signal_ignored"] == 1
             and "signal" in (run.why or "") else [f"signals: {kinds['signal_ignored']}, {run.why}"],
             units=["second_floor", "primary_bedroom"], optional=[], phases=["ab"])

    def deaf_later(cloud, ha, sub, clock):
        async def deafen():
            await clock.sleep(500)
            cloud.deaf.add("SERIAL1")
        orig = cloud.open

        async def opened():
            await orig()
            cloud.later(deafen())
        cloud.open = opened
    scenario("restore-fails", 3, setup=deaf_later, mode="run", blocks=1, listen_min=1,
             minutes=45, units=["second_floor", "primary_bedroom"], optional=[], phases=["ab"],
             check=lambda run, *_: [] if any("primary_bedroom is NOT verified" in b
                                             for b in run.bad) else [f"bad: {run.bad}"])

    def guard_stuck(cloud, ha, sub, clock):
        ha.stuck = True
    scenario("guard-stuck", 3, setup=guard_stuck, mode="run", blocks=1, listen_min=1, minutes=60,
             units=["second_floor"], optional=[], phases=["ab"],
             check=lambda run, *_: [] if any("NOT back on" in b for b in run.bad)
             else [f"bad: {run.bad}"])

    def warm_room(cloud, ha, sub, clock):
        cloud.recs["SERIAL0"]["roomTemp"] = 23.5   # t4's 18/24 is not allowed here

    def all_skipped(run, cloud, ha, rows, kinds):
        return [] if kinds["trial_skip"] >= 1 and not any(
            c.get("spCool") == 24 for _, c in cloud.sends) else ["18/24 was sent to a 23.5 C room"]
    scenario("warm-room", 0, setup=warm_room, check=all_skipped, mode="run", rounds=1,
             listen_min=1, minutes=45, units=["second_floor"], optional=[], phases=["t4"])
    go = f"{args.out}-app_go-{stamp}"

    def app_setup(cloud, ha, sub, clock):
        def ready():
            async def jack():
                await clock.sleep(40)
                open(go, "w").close()
                await clock.sleep(20)
                await cloud.send("SERIAL0", {"spCool": 25.5})   # the app's write
            cloud.later(jack())
        sub.on_ready = ready

    def app_check(run, cloud, ha, rows, kinds):
        os.remove(go)
        return [k for k in ("app_go", "app_change_seen", "unstamped_change") if not kinds[k]] + (
            [] if any(r["kind"] == "trial_end" and r["arm"] == "app" for r in rows)
            else ["no app trial_end"])
    scenario("app", 0, setup=app_setup, check=app_check, mode="app", go=go, go_wait=10,
             listen_min=1, units=["second_floor"], optional=[], phases=[])

    def touch_all(run, cloud, ha, rows, kinds):
        return [] if len(cloud.sends) == 3 else [f"{len(cloud.sends)} restore sends, expected 3"]
    scenario("restore-mode", 0, check=touch_all, mode="restore",
             units=["second_floor", "primary_bedroom", "living_kitchen"], optional=[], phases=[])
    # ---- fault tests: each one is a way the night could go wrong -------------------
    print("fault tests:")
    state = {}

    def hook(fn):
        """A setup that runs fn(run, cloud, ha, clock, live_task) inside the run's loop."""
        def setup(cloud, ha, sub, clock):
            def on_run(run):
                run.test_task = asyncio.ensure_future(
                    fn(run, cloud, ha, clock, asyncio.current_task()))
            sub.on_run = on_run
        return setup

    def only_restores_after(rows, mono):
        late = [r for r in rows if r["kind"] == "send" and r["m"] > mono
                and r.get("send_kind") != "restore"]
        return [f"{len(late)} test sends after the fault: {late[:2]}"] if late else []

    def home_and_guarded(cloud, ha):
        out = [f"{s} ended on {r['spHeat']}/{r['spCool']} {r['operationMode']}"
               for s, r in cloud.recs.items() if any(x == s for x, _ in cloud.sends)
               and ((r["spHeat"], r["spCool"]) != (15.5, 26.5) or r["operationMode"] not in AUTO)]
        return out + [f"guards: {ha.states}" for g in GUARDS if ha.states[g] != "on"][:1]

    # 1. `restore` without --apply writes nothing, to the cloud or to Home Assistant.
    scenario("restore-no-apply", 0, mode="restore", apply=False, optional=[], phases=[],
             units=["second_floor", "primary_bedroom", "living_kitchen"],
             check=lambda run, cloud, ha, rows, kinds: [] if not cloud.sends and not ha.writes
             else [f"{len(cloud.sends)} sends, {len(ha.writes)} HA writes"])

    # 2. The run task is cancelled from outside while a POST is in flight.
    async def cancel_in_post(run, cloud, ha, clock, task):
        cloud.slow = dict.fromkeys(cloud.recs, 30)
        while not (cloud.inflight and run.guards_off):
            await asyncio.sleep(0.002)
        state["cancel"] = clock.mono()
        task.cancel()

    def cancel_check(run, cloud, ha, rows, kinds):
        out = only_restores_after(rows, state["cancel"]) + home_and_guarded(cloud, ha)
        if "cancelled" not in (run.why or ""):
            out.append(f"stopped for: {run.why}")
        if any(not t.done() for t in run.tasks):
            out.append("a task of the run is still alive")
        return out
    scenario("cancel-during-post", 2, setup=hook(cancel_in_post), check=cancel_check, mode="run",
             blocks=1, listen_min=1, minutes=60, units=["second_floor", "primary_bedroom"],
             optional=[], phases=["ab"])

    # 3. The restore record matches 15.5/26.5 but says the unit is not connected.
    async def go_offline(run, cloud, ha, clock, task):
        while len(cloud.sends) < 4:
            await asyncio.sleep(0.002)
        cloud.offline.add("SERIAL1")

    def offline_check(run, cloud, ha, rows, kinds):
        rec = cloud.recs["SERIAL1"]
        checks = [r for r in rows if r["kind"] == "restore_check" and r["unit"] == "primary_bedroom"]
        out = []
        if (rec["spHeat"], rec["spCool"]) != (15.5, 26.5) or rec["connected"] is not False:
            out.append(f"the fixture did not end matching and disconnected: {rec}")
        if not checks or any(r["ok"] for r in checks) or not any(
                False in r["connected"] for r in checks):
            out.append(f"restore checks: {[(r['ok'], r['connected']) for r in checks]}")
        if not any("primary_bedroom is NOT verified" in b for b in run.bad):
            out.append(f"bad: {run.bad}")
        return out
    scenario("restore-disconnected", 3, setup=hook(go_offline), check=offline_check, mode="run",
             blocks=1, listen_min=1, minutes=60, units=["second_floor", "primary_bedroom"],
             optional=[], phases=["ab"])

    # 4. The room reading turns into NaN after preflight.
    async def nan_room(run, cloud, ha, clock, task):
        while not run.guards_off:
            await asyncio.sleep(0.001)
        for rec in cloud.recs.values():
            rec["roomTemp"] = float("nan")

    def nan_check(run, cloud, ha, rows, kinds):
        out = [] if not cloud.sends else [f"{len(cloud.sends)} sends with a NaN room"]
        if not kinds["trial_skip"] + kinds["send_refused"]:
            out.append("nothing was refused")
        return out
    scenario("room-not-finite", 0, setup=hook(nan_room), check=nan_check, mode="run", blocks=1,
             rounds=1, listen_min=1, minutes=60, units=["second_floor", "primary_bedroom"],
             optional=[], phases=["ab", "t4"])

    # 5. The log file stops taking writes in the middle of the run.
    async def break_log(run, cloud, ha, clock, task):
        while len(cloud.sends) < 4:
            await asyncio.sleep(0.002)

        class Broken:
            def write(self, _):
                raise OSError("disk full")

            def flush(self):
                pass

            def close(self):
                pass
        state["broken"], real = len(cloud.sends), run.log.jl
        run.log.jl = Broken()
        real.close()

    def log_check(run, cloud, ha, rows, kinds):
        late = [c for _, c in cloud.sends[state["broken"]:] if c != HOME]
        out = [f"{len(late)} test sends after the log broke: {late[:2]}"] if late else []
        if not any("log could not be written" in b for b in run.bad):
            out.append(f"bad: {run.bad}")
        if "log could not be written" not in (run.why or ""):
            out.append(f"stopped for: {run.why}")
        if any(u.touched and u.restored is not True for u in run.units.values()):
            out.append("a unit was not restored")
        return out + home_and_guarded(cloud, ha)
    scenario("log-write-fails", 3, setup=hook(break_log), check=log_check, mode="run", blocks=1,
             listen_min=1, minutes=60, units=["second_floor", "primary_bedroom"], optional=[],
             phases=["ab"])

    # 6. The adapter never takes the settled control's 17/25.
    def ignore_settled(cloud, ha, sub, clock):
        cloud.deaf_when = lambda serial, c: c.get("spHeat") == 17

    def settled_check(run, cloud, ha, rows, kinds):
        skipped = [r for r in rows if r["kind"] == "trial_skip" and r.get("gap") == "settled"]
        ended = [r for r in rows if r["kind"] == "trial_end" and r["arm"] == "t4"
                 and r.get("gap") == "settled"]
        finals = [r for r in rows if r["kind"] == "send" and r["why"] == "final"
                  and "settled" in str(r["trial"])]
        return ([] if skipped and not ended and not finals else
                [f"settled: {len(skipped)} skipped, {len(ended)} scored, {len(finals)} B sends"])
    scenario("settled-unverified", 0, setup=ignore_settled, check=settled_check, mode="run",
             rounds=1, listen_min=1, units=["second_floor"], optional=[], phases=["t4"])

    # 7. One unit's pushes stop while the other unit's go on.
    async def blackout(run, cloud, ha, clock, task):
        while not run.guards_off:
            await asyncio.sleep(0.002)
        cloud.mute.add("SERIAL0")

    def blackout_check(run, cloud, ha, rows, kinds):
        silent = [r for r in rows if r["kind"] == "socket_silent"]
        if not silent or any(r["units"] != ["second_floor"] for r in silent):
            return [f"socket_silent rows: {[r.get('units') for r in silent]}"]
        at = silent[0]["m"]
        out = []
        if not any(r["kind"] == "push" and r["unit"] == "primary_bedroom" and r["m"] > at - 300
                   and r["m"] < at for r in rows):
            out.append("the other unit was not pushing during the blackout")
        if not any(r["kind"] == "socket_subscribe" and r["m"] > at for r in rows):
            out.append("no new connection after the blackout was seen")
        if not any(r["kind"] == "trial_end" and "socket_gap" in r["flags"] for r in rows):
            out.append("no trial carries the socket_gap flag")
        return out
    scenario("unit-socket-blackout", 0, setup=hook(blackout), check=blackout_check, mode="run",
             blocks=1, listen_min=1, minutes=60, units=["second_floor", "primary_bedroom"],
             optional=[], phases=["ab"])

    # 8. A POST is answered 401: nothing is repeated before a new GET and a new check.
    async def refuse(run, cloud, ha, clock, task):
        while not run.guards_off:
            await asyncio.sleep(0.002)
        cloud.refuse_once.add("SERIAL0")

    def refuse_check(run, cloud, ha, rows, kinds):
        mine = [r for r in rows if r["unit"] == "second_floor" and r["kind"] in ("send", "get")]
        i = next((i for i, r in enumerate(mine) if r.get("status") == 401), None)
        if i is None:
            return ["no 401 was seen"]
        nxt = [r for r in mine[i + 1:] if r["kind"] == "send" or r.get("why") == "pre-send"][:2]
        ok = (len(nxt) == 2 and nxt[0]["kind"] == "get" and nxt[1]["kind"] == "send"
              and nxt[1]["attempt"] == 2 and nxt[1]["status"] == 200)
        return [] if ok else [f"after the 401: {[(r['kind'], r.get('why')) for r in nxt]}"]
    scenario("post-401", 0, setup=hook(refuse), check=refuse_check, mode="run", blocks=1,
             listen_min=1, minutes=60, units=["second_floor"], optional=[], phases=["ab"])

    # ---- replay fixtures: hand-made observations through score() and analyze.py -----
    print("replay fixtures (score() and analyze.py on hand-made observations):")

    def fixture(name, problems, shown):
        print(f"  {name}: {shown}" + (f" -- FAILED: {problems}" if problems else " -- ok"))
        failures.extend(f"{name}: {p}" for p in problems)

    def bench():
        clock = Clock()
        log = types.SimpleNamespace(emit=lambda *a, **k: None, failed=None)
        cloud = types.SimpleNamespace(skew=0.0, login_mono=0.0)
        run = types.SimpleNamespace(cloud=cloud, log=log, clock=clock, t0=0.0, listener=None)
        unit = Unit("second_floor", "SERIAL0", run)
        now = clock.mono()

        def rec(at, heat, cool):
            return {"updatedAt": iso(clock.epoch(now + at)), "spHeat": heat, "spCool": cool,
                    "operationMode": "autoHeat", "power": 1, "connected": True, "realValues": {}}

        def see(mono, src, r):
            unit.obs.append((now + mono, src, parse(r["updatedAt"]), r))
        unit.seen = {"spHeat": [18.0], "spCool": [24.0]}
        base = rec(-100, 18.0, 24.0)
        unit.top, unit.reported, unit.rec = parse(base["updatedAt"]), base, base
        return unit, now, rec, see

    # A. Arm D: the echo of the second command lies over the report of the first.
    unit, now, rec, see = bench()
    t = unit.begin("D", {"spHeat": 17.0, "spCool": 25.0}, prev={"spHeat": 16.5, "spCool": 25.5})
    t["posts"] += [(now + 1, now + 1.2), (now + 10, now + 10.3)]
    first = rec(5, 16.5, 25.5)                       # the adapter reports the first command
    see(5.5, "push", first)
    echo = {**first, "spHeat": 17.0, "spCool": 25.0}  # same updatedAt, the command laid over it
    see(11, "get", echo)
    res = unit.score(t, echo, None)
    res["fresh"] = unit.fresh_part({"how": "none", "rec": None, "followup": echo,
                                    "candidates": []}, t["expect"])
    bad = []
    if res["first_match"] is not None or not res["never_matched"]:
        bad.append("the echo was taken for a matching report")
    if res["end_get"]["state"] != "unknown" or not res["end_get"]["echo_only"]:
        bad.append(f"end GET scored {res['end_get']['state']}")
    if analyze.ended_wrong(res) is not None or analyze.lost(res) is not None:
        bad.append("the end state was scored instead of unknown")
    fixture("D echo over an older report", bad,
            f"first match {res['first_match']}, end GET {res['end_get']['state']} (echo only), "
            f"ended wrong {analyze.ended_wrong(res)}, in the table as "
            f"{analyze.frac([res], analyze.ended_wrong)}")

    # B. A GET and a push carry the same updatedAt and different setpoints.
    unit, now, rec, see = bench()
    t = unit.begin("S", {"spHeat": 17.0, "spCool": 25.0})
    t["posts"].append((now + 1, now + 1.2))
    report = rec(30, 17.0, 25.0)
    see(30.5, "push", report)
    see(31, "get", {**report, "spHeat": 18.0, "spCool": 24.0})
    res = unit.score(t, None, None)
    bad = []
    if "sources_disagree" not in res["flags"]:
        bad.append(f"flags {res['flags']}")
    if res["first_match"] is not None or res["bounce"]:
        bad.append("one of the two was believed")
    if analyze.bounced_win(res) is not None or analyze.never_matched(res) is not None:
        bad.append("the watch was scored instead of unknown")
    fixture("GET and push, same stamp, disagree", bad,
            f"flags {res['flags']}, first match {res['first_match']}, bounce in the table as "
            f"{analyze.frac([res], analyze.bounced_win)}")

    # C. No end GET and no forced read.
    unit, now, rec, see = bench()
    t = unit.begin("S", {"spHeat": 17.0, "spCool": 25.0})
    t["posts"].append((now + 1, now + 1.2))
    see(30.5, "push", rec(30, 17.0, 25.0))
    res = unit.score(t, None, None)
    res["fresh"] = unit.fresh_part({"how": "none", "rec": None, "followup": None,
                                    "candidates": []}, t["expect"])
    bad = []
    if res["end_get"]["state"] != "unknown" or res["fresh"]["state"] != "unknown":
        bad.append(f"end {res['end_get']['state']}, forced {res['fresh']['state']}")
    if analyze.ended_wrong(res) is not None or analyze.lost(res) is not None:
        bad.append("a missing end was scored")
    if analyze.frac([res], analyze.lost) != "0/0 ?1":
        bad.append(f"table shows {analyze.frac([res], analyze.lost)}")
    fixture("missing endpoint evidence", bad,
            f"first match {res['first_match']}, ended wrong {analyze.ended_wrong(res)}, "
            f"persistent loss in the table as {analyze.frac([res], analyze.lost)}")

    # D. t4 cells: an unverified settled control and a missed gap stay out.
    cells = [({"gap": "settled", "timing": {"settled_verified": False, "gap_got": 240.4}}, False),
             ({"gap": "settled", "timing": {"settled_verified": None, "gap_got": 240.4}}, False),
             ({"gap": "settled", "timing": {"settled_verified": True, "gap_got": 240.4}}, True),
             ({"gap": 5, "timing": {"gap_got": 7.4}}, False),
             ({"gap": 5, "timing": {"gap_got": 5.6}}, True),
             ({"gap": 5, "timing": {}}, False)]
    bad = [f"{c} -> {analyze.gap_cell(c)}" for c, want in cells if analyze.gap_cell(c) is not want]
    fixture("unverified settled control, missed gap", bad,
            f"{sum(1 for c, w in cells if not w)} of {len(cells)} hand-made trials kept out")

    # E. Two runs with the same unit and block are two strata; unknown is left out.
    trials = [{"run": r, "unit": "second_floor", "block": 1, "arm": a, "y": y}
              for r in ("a", "b") for a, y in (("S", True), ("D", False), ("S", None), ("D", False))]
    perm = analyze.permutation(trials, lambda t: t["y"], rounds=200)
    bad = [] if perm and perm[2] == 2 else [f"strata: {perm}"]
    fixture("permutation strata", bad, f"{perm[2] if perm else 0} strata from 2 runs x 1 block, "
            f"D - S = {perm[0]:+.2f} on known outcomes only")

    # F. The hold detector: only a GET with a strictly newer stamp, dated 15 s or more
    # after X, on X's pair, releases. Fed by hand; 1000.0 is the X POST on both clocks.
    def det_run(feeds, skew=0.0, pre=990.0):
        det = HoldDetector((17, 25), 0.0, 1000.0, pre)
        out = []
        for recv, at, heat, cool, more in feeds:
            rec = None if at is None else {
                "updatedAt": iso(1000.0 + at + (skew or 0.0)), "spHeat": heat, "spCool": cool,
                "operationMode": "autoHeat", "power": 1, "connected": True, "realValues": {}, **more}
            out.append(det.feed(rec, recv, skew))
        return det, out
    bad = []
    det, ev = det_run([(2, 1.5, 17, 25, {}), (7, 6.5, 17, 25, {}), (12, 6.5, 18, 24, {})])
    if ev != ["early_match", "early_match", "same_stamp_change"] or det.matched or det.off:
        bad.append(f"echo and same-stamp change: {ev}")
    if det.decide(19.9) or det.decide(60) or det.decide(109.9) or det.decide(110) != "cap110":
        bad.append("silence must wait for +110 s")
    det, ev = det_run([(2, 1.5, 17, 25, {}), (41, 40, 17, 24, {}), (46, 45, 17, 25, {})])
    if ev != ["early_match", "off_target", "match"] or det.decide(46) != "detector":
        bad.append(f"two-step: {ev}")
    det, ev = det_run([(16, 15.2, 18, 25, {})])
    if ev != ["off_target"] or det.decide(110) or det.decide(119.9) or det.decide(120) != "cap120":
        bad.append(f"off target must wait for a match or +120 s: {ev}")
    det, ev = det_run([(12, 11, 17, 25, {})])
    if ev != ["early_match"] or det.decide(30):
        bad.append(f"a report dated +11 s released: {ev}")
    det, ev = det_run([(14, 16, 17, 25, {})])   # stamped after the read that carried it
    if ev != ["stamp_ahead_of_read"] or det.decide(30):
        bad.append(f"a stamp ahead of its read released: {ev}")
    det, ev = det_run([(30, 29, 17, 25, {})], skew=None)
    if ev != ["no_clock_offset"] or det.decide(60):
        bad.append(f"released without a clock offset: {ev}")
    det, ev = det_run([(30, 29, 17, 25, {"realValues": {"spHeat": 18}}), (31, 29.5, 17, 25, {"connected": False}),
                       (32, None, 0, 0, {}), (40, 39, 17, 25, {"operationMode": "auto"})])
    if ev != ["match_pending", "unusable", "failed_poll", "unusable"] or det.decide(60) or det.failed != 1:
        bad.append(f"pending, offline, failed and echo-mode reads: {ev}")
    det, ev = det_run([(30, 29, 17, 25, {}), (50, 49, 17, 24, {})])
    if ev != ["match", "off_target"] or det.decide(60) or det.decide(120) != "cap120":
        bad.append(f"an off-target report after a match must withdraw it: {ev}")
    det, ev = det_run([(30, 29, 17, 25, {})])
    if det.decide(19) or det.decide(30) != "detector":
        bad.append("a match before Y is due must wait for +20 s, then release")
    fixture("hold detector", bad, "echo, same-stamp change, early stamp, stamp ahead of the read, no "
            "clock offset, pending realValues, off target, withdrawal, both caps")

    # G. The scoring reads of a hold trial.
    def end(at, heat, cool, **more):
        return {"updatedAt": iso(2000.0 + at), "spHeat": heat, "spCool": cool, "power": 1,
                "operationMode": "autoHeat", "connected": True, "realValues": {}, **more}
    want, bad = (15.5, 26.5), []
    cases = [(end(5, 15.5, 26.5), "correct"), (end(30, 17, 25), "wrong"), (end(30, 15.5, 25), "wrong"),
             (end(-50, 15.5, 26.5), "unknown"),                       # the echo over the old report
             (end(5, 15.5, 26.5, connected=False), "unknown"),
             (end(5, 15.5, 26.5, operationMode="cool"), "unknown"), (None, "unknown")]
    for rec, state in cases:
        got = endpoint(rec, want, 1990.0, 2000.0, 0.0)
        if got["state"] != state:
            bad.append(f"{rec and sp(rec)} {rec and rec['updatedAt']}: {got['state']} ({got['why']})")
    if endpoint(end(5, 15.5, 26.5), want, 1990.0, 2000.0, None)["state"] != "unknown":
        bad.append("scored without a clock offset")
    if endpoint(end(5, 17, 25), want, 1990.0, 2000.0, 0.0, "another writer")["state"] != "unknown":
        bad.append("scored a read another writer touched")
    e = lambda *s: [{"state": x} for x in s]  # noqa: E731
    if [outcome(e("correct", "correct")), outcome(e("wrong", "correct")), outcome(e("correct", "wrong")),
            outcome(e("correct", "unknown")), outcome(e("unknown", "wrong"))] != [
            "ok", "loss", "loss", "unknown", "loss"]:
        bad.append("outcome(): one wrong read is a loss, one unknown read is not ok")
    fixture("hold scoring reads", bad, f"{len(cases) + 2} reads, 5 pairs of reads")

    # H. The decision rule in analyze.py, per workload.
    def made(arm, n, lost=0, gap=160.0, release="clock", shadow=None, unknown=0):
        return [{"arm": arm, "unit": ("second_floor", "living_kitchen")[i % 2],
                 "outcome": "loss" if i < lost else "unknown" if i < lost + unknown else "ok",
                 "hold": {"gap_got": gap, "on_time": True, "release": release,
                          "shadow": {"reason": shadow}}} for i in range(n)]
    bad, names = [], []
    for kind, pre, n_smart, n_fixed in (("pair", "hold-", 32, 12), ("burst", "burst-", 16, 8)):
        ctl = made("hold-ctl20", 12, lost=4, gap=20.0)
        fixed = made(pre + "fixed160", n_fixed)
        flat = made(pre + "flat110", 4, gap=110.0, shadow="cap110")
        quick = n_smart * 3 // 4
        fast = (made(pre + "smart", quick, gap=60.0, release="detector")
                + made(pre + "smart", n_smart - quick, gap=110.2, release="cap110"))
        want = [("clean night", ctl + fixed + flat + fast, "ACCEPT"),
                ("one smart loss", ctl + fixed + flat + made(pre + "smart", 1, lost=1, gap=60.0,
                                                             release="detector") + fast[1:], "KEEP 160 s"),
                ("an unknown smart trial", ctl + fixed + flat + made(
                    pre + "smart", 1, unknown=1, gap=60.0, release="detector") + fast[1:], "INCONCLUSIVE"),
                ("one smart trial short", ctl + fixed + flat + fast[1:], "INCONCLUSIVE"),
                ("fixed arm lost", ctl + made(pre + "fixed160", n_fixed, lost=1) + flat + fast, "INCONCLUSIVE"),
                ("control lost once", made("hold-ctl20", 12, lost=1, gap=20.0) + fixed + flat + fast,
                 "INCONCLUSIVE"),
                ("flat110 lost on the same path", ctl + fixed + made(
                    pre + "flat110", 4, lost=1, gap=110.0, shadow="cap110") + fast, "KEEP 160 s"),
                ("too slow", ctl + fixed + flat + made(pre + "smart", n_smart // 2 - 2, gap=60.0,
                                                       release="detector")
                 + made(pre + "smart", n_smart - n_smart // 2 + 2, gap=110.2, release="cap110"), "NO SWITCH")]
        bad += [f"{kind}, {name}: {analyze.hold_rule(trials, kind)[1]}" for name, trials, verdict in want
                if not analyze.hold_rule(trials, kind)[1].startswith(verdict)]
        names = [f"{name} -> {verdict}" for name, _, verdict in want]
        other = "burst" if kind == "pair" else "pair"
        if not analyze.hold_rule(want[0][1], other)[1].startswith("INCONCLUSIVE"):
            bad.append(f"a clean {kind} night qualified the {other} workload")
    fixture("hold decision rule", bad, "pairs and bursts apart: " + ", ".join(names))

    try:
        failures += asyncio.run(loopback(args, stamp))
        failures += asyncio.run(recovery(args, stamp))
    except ImportError as err:
        print(f"  loopback: skipped ({err.name} is not installed)")
    print("selftest FAILED:\n  " + "\n  ".join(failures) if failures else "selftest passed")
    return 1 if failures else 0


async def loop_server(clock, seed, tricks=True):
    """A server on 127.0.0.1 that wraps the simulated cloud and Home Assistant. Its
    Date header is the simulated clock, so a client in another process can measure
    its offset. tricks: answer 401 once and drop the socket once."""
    import socketio
    from aiohttp import web
    fake = FakeCloud(clock, random.Random(seed))
    fha = FakeHA(fake, clock)
    fake.log = fha.log = argparse.Namespace(secret=lambda *a: None)
    state = {"token": None, "n": 0, "refused": 0, "conns": {}, "dropped": False,
             "login_down": False, "on_send": None, "on_ha": None}
    sio = socketio.AsyncServer(async_mode="aiohttp")
    app = web.Application()
    sio.attach(app)

    async def stamp_date(request, response):
        response.headers["Date"] = email.utils.formatdate(clock.epoch(clock.mono()), usegmt=True)
    app.on_response_prepare.append(stamp_date)

    def new_token():
        state["n"] += 1
        body = base64.urlsafe_b64encode(json.dumps(
            {"id": fake.user, "exp": int(time.time()) + 1199, "n": state["n"]}).encode())
        state["token"] = "eyJhbGciOiJIUzI1NiJ9." + body.decode().rstrip("=") + ".c2lnbmF0dXJl"
        return state["token"]

    async def login(request):
        body = await request.json()
        if state["login_down"]:
            return web.json_response({}, status=503)
        if body.get("password") != "LOOP-PASSWORD":
            return web.json_response({}, status=403)
        return web.json_response({"token": {"access": new_token(), "refresh": "REFRESH-SECRET"},
                                  "email": "someone@example.com"})

    def authorised(request):
        return request.headers.get("Authorization") == f"Bearer {state['token']}"

    async def cloud_get(request):
        if not authorised(request):
            return web.json_response({}, status=401)
        if (tricks and "/devices/" in request.path and len(fake.sends) >= 2
                and not state["refused"]):
            state["refused"] = 1
            new_token()          # the old token stops working: the client must log in again
            return web.json_response({}, status=401)
        r = await fake.get(request.path[3:])
        return web.json_response(r.body, status=r.status)

    async def cloud_send(request):
        if not authorised(request):
            return web.json_response({}, status=401)
        body = await request.json()
        r = await fake.send(body["deviceSerial"], body["commands"])
        if state["on_send"]:
            state["on_send"](body["deviceSerial"])
        if tricks and len(fake.sends) == 4 and not state["dropped"]:
            state["dropped"] = True
            for sid in list(state["conns"]):
                await sio.disconnect(sid)
        return web.json_response(r.body, status=r.status)

    async def ha_any(request):
        if request.headers.get("Authorization") != "Bearer HA-LOOP-TOKEN":
            return web.json_response({}, status=401)
        parts = request.path.split("/")
        if parts[2] == "states":
            r = await fha.state(parts[3])
        elif parts[2] == "services":
            r = await fha.service(parts[3], parts[4], await request.json())
            if state["on_ha"]:
                state["on_ha"](parts[3], parts[4])
        elif parts[2] == "config" and len(parts) == 3:
            return web.json_response({"time_zone": await fha.tz()})
        elif parts[2] == "config":
            if request.method == "POST":
                r = await fha.auto_set(parts[-1], await request.json())
            elif request.method == "DELETE":
                r = await fha.auto_delete(parts[-1])
            else:
                r = await fha.auto_get(parts[-1])
        elif parts[2] == "template":
            asked = (await request.json()).get("template", "")
            found = re.search(r"'eq', '([^']+)'", asked)
            if found:
                return web.Response(text=await fha.auto_entity(found.group(1)))
            return web.Response(text="0123456789abcdef0123456789abcdef")
        else:
            key = "second_floor"
            r = await fha.diag(key)
            return web.json_response({"home_assistant": {"installation_type": "x"},
                                      "data": r.body})
        return web.json_response(r.body, status=r.status)

    @sio.event
    async def connect(sid, environ, auth):
        if (auth or {}).get("token") != state["token"]:
            return False
        loop = asyncio.get_running_loop()

        def on_event(event, args):
            loop.create_task(sio.emit(event, args if len(args) > 1 else args[0], to=sid))
        conn = FakeConn(fake, on_event, lambda: None)
        fake.conns.append(conn)
        state["conns"][sid] = conn

    @sio.event
    async def disconnect(sid, *_):
        conn = state["conns"].pop(sid, None)
        if conn in fake.conns:
            fake.conns.remove(conn)

    @sio.on("*")
    async def any_event(event, sid, *data):
        conn = state["conns"].get(sid)
        if conn is not None:
            await conn.emit(event, data if len(data) > 1 else data[0])

    app.router.add_post("/v3/login", login)
    app.router.add_post("/v3/devices/send-command", cloud_send)
    app.router.add_get("/v3/{tail:.*}", cloud_get)
    app.router.add_route("*", "/api/{tail:.*}", ha_any)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return types.SimpleNamespace(fake=fake, fha=fha, state=state, runner=runner, port=port,
                                 url=f"http://127.0.0.1:{port}")


async def loopback(args, stamp):
    """The real clients (aiohttp, Socket.IO, the Home Assistant calls) against a
    server on 127.0.0.1 that wraps the simulated cloud. One ab block, time x20.
    The server answers 401 once and drops the socket once."""
    global BASE, SOCKET
    clock = Clock(scale=20)
    srv = await loop_server(clock, 11)
    fake, runner, port = srv.fake, srv.runner, srv.port
    old = BASE, SOCKET
    BASE, SOCKET = f"http://127.0.0.1:{port}/v3", f"http://127.0.0.1:{port}"
    await fake.open()
    sub = namespace(args, out=f"{args.out}-loopback", mode="run", units=["second_floor"],
                    optional=[], phases=["ab"], blocks=1, listen_min=1, minutes=60)
    started = time.monotonic()
    try:
        cloud = RealCloud({"username": "loop-user@example.com", "password": "LOOP-PASSWORD"}, clock)
        ha = RealHA({"url": f"http://127.0.0.1:{port}", "token": "HA-LOOP-TOKEN"}, clock)
        run = await live(sub, cloud, ha, clock, f"selftest-{stamp}-loopback")
    finally:
        BASE, SOCKET = old
        await fake.close()
        await runner.cleanup()
    rows = read_lines(run.log.paths[0])
    kinds = collections.Counter(r["kind"] for r in rows)
    raw = open(run.log.paths[0], encoding="utf-8").read() + open(
        run.log.paths[1], encoding="utf-8").read()
    problems = [f"'{n}' reached the output" for n in (
        "SERIAL", "USER-ID", "LOOP-PASSWORD", "loop-user", "HA-LOOP-TOKEN", "REFRESH-SECRET",
        "eyJhbGci", "127.0.0.1", "0123456789abcdef") if n in raw]
    if run.rc != 0:
        problems.append(f"exit code {run.rc} ({run.why}; {run.bad})")
    if fake.violations:
        problems.append(f"sends outside the limits or margin: {fake.violations[:3]}")
    for kind, least in (("login_ok", 2), ("http_retry", 1), ("socket_up", 1), ("trial_end", 5),
                        ("push", 20), ("fresh", 5), ("restore_check", 1), ("ha_check", 1)):
        if kinds[kind] < least:
            problems.append(f"{kinds[kind]} {kind} lines, expected at least {least}")
    skew = [r.get("skew") for r in rows if r["kind"] == "send"][-1:]
    print(f"  loopback (real clients, 127.0.0.1): rc {run.rc}, {len(fake.sends)} sends, "
          f"{kinds['trial_end']} trials, {kinds['login_ok']} logins, {kinds['socket_up']} "
          f"reconnects, clock offset measured {skew}, {time.monotonic() - started:.0f} s"
          + (f" -- FAILED: {problems}" if problems else " -- ok"))
    return [f"loopback: {p}" for p in problems]


async def recovery(args, stamp):
    """The real supervisor, the real run and the real recovery commands, each its
    own process, against a server on 127.0.0.1 (time x20). The run is killed or
    frozen at the worst moments; what counts is the state of the simulated house
    afterwards. Every case leaves OUT-rec-<name>.{status,supervisor,summary}.json and
    .intent.jsonl."""
    print("supervisor recovery (real processes against 127.0.0.1):")
    here, failures = os.path.dirname(os.path.abspath(__file__)), []
    creds = b'{"username": "loop-user@example.com", "password": "LOOP-PASSWORD"}'

    async def case(name, strike_at=None, sig=signal.SIGKILL, login_down=False, apply=True,
                   stale="600", want_exit=0, want_action="recover", want_units=None,
                   want_home=True):
        clock = Clock(scale=20)
        srv = await loop_server(clock, 13, tricks=False)
        fake, fha, state = srv.fake, srv.fha, srv.state
        await fake.open()
        out = f"{args.out}-rec-{name}"
        for old in (".intent.jsonl", ".status.json", ".supervisor.json"):
            if os.path.exists(out + old):
                os.remove(out + old)
        sites = out + ".sites.json"
        with open(sites, "w", encoding="utf-8") as fh:
            json.dump({"austin": {"url": srv.url, "token": "HA-LOOP-TOKEN"}}, fh)
        loop, mark, seen = asyncio.get_running_loop(), {}, set()

        def strike():
            if mark:
                return
            try:
                with open(out + ".intent.jsonl", encoding="utf-8") as fh:
                    pid = next(x["pid"] for x in map(json.loads, fh) if x["what"] == "start")
            except (OSError, StopIteration, ValueError):
                return
            mark.update(at=round(clock.mono(), 1), pid=pid, ha_writes=len(fha.writes),
                        sends=len(fake.sends), signal=sig.name)
            state["login_down"] = login_down
            os.kill(pid, sig)

        def on_ha(domain, service):
            if strike_at == "guard" and (domain, service) == ("automation", "turn_off"):
                loop.call_later(0.02, strike)

        def on_send(serial):
            seen.add(serial)
            if strike_at == "post" and len(seen) >= 2:
                loop.call_later(0.02, strike)
        state["on_ha"], state["on_send"] = on_ha, on_send
        if strike_at is None:
            state["login_down"] = login_down
        cmd = [sys.executable, os.path.join(here, "lab_supervisor.py"), out, "--poll", "0.2",
               "--stale", stale, "--grace", "3", "--", "run", out] + (
                   ["--apply"] if apply else []) + [
               "--units", "second_floor,primary_bedroom", "--optional", "", "--phases", "ab",
               "--blocks", "1", "--listen-min", "1", "--minutes", "60", "--ha-sites", sites]
        env = {**os.environ, "KUMO_LAB_LOOPBACK": srv.url, "KUMO_LAB_SCALE": "20"}
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, env=env)
            printed, _ = await asyncio.wait_for(proc.communicate(creds), 900)
        finally:
            await fake.close()
            await srv.runner.cleanup()
        os.remove(sites)

        def load(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    return json.load(fh)
            except (OSError, ValueError):
                return None
        result = load(out + ".supervisor.json") or {}
        try:
            with open(out + ".intent.jsonl", encoding="utf-8") as fh:
                intent = [json.loads(x) for x in fh]
        except OSError:
            intent = []
        used = {s for s, _ in fake.sends}
        units = {k: {"spHeat": fake.recs[s]["spHeat"], "spCool": fake.recs[s]["spCool"],
                     "mode": fake.recs[s]["operationMode"], "commanded": s in used}
                 for k, s in fha.serial.items()}
        summary = {
            "case": name, "struck": mark or None, "supervisor_exit": proc.returncode,
            "child_exit": result.get("run_rc"), "action": result.get("action"),
            "reason": result.get("reason"), "recovered_units": result.get("units"),
            "scope_from": result.get("scope_from"), "guards_rc": result.get("guards_rc"),
            "restore_rc": result.get("restore_rc"),
            "final_guard_readbacks": {g: fha.states[g] for g in GUARDS},
            "final_units": units, "failsafe_left_in_ha": sorted(fha.automations),
            "ha_writes_after_strike": [list(w[:2]) + [w[2].get("entity_id")]
                                       for w in fha.writes[mark.get("ha_writes", 0):]] if mark
            else None,
            "cloud_sends_after_strike": [c for _, c in fake.sends[mark.get("sends", 0):]] if mark
            else None,
            "ha_writes_total": len(fha.writes), "cloud_sends_total": len(fake.sends),
            "intent": [{k: v for k, v in x.items() if k != "t"} for x in intent],
            "status_file": load(out + ".status.json")}
        with open(out + ".summary.json", "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=1)
        bad = []
        if proc.returncode != want_exit:
            bad.append(f"supervisor exit {proc.returncode}, expected {want_exit}")
        if result.get("action") != want_action:
            bad.append(f"action {result.get('action')}: {result.get('reason')}")
        if any(v != "on" for v in summary["final_guard_readbacks"].values()):
            bad.append(f"guards {summary['final_guard_readbacks']}")
        if want_units is not None and sorted(result.get("units") or []) != sorted(want_units):
            bad.append(f"recovered units {result.get('units')}")
        home = all((u["spHeat"], u["spCool"]) == (15.5, 26.5) and u["mode"] in AUTO
                   for u in units.values() if u["commanded"])
        if want_home and not home:
            bad.append(f"units {units}")
        if fake.violations:
            bad.append(f"sends outside the limits: {fake.violations[:2]}")
        if strike_at and not mark:
            bad.append("the run was never struck")
        text = printed.decode(errors="replace") + json.dumps(summary)
        for needle in ("LOOP-PASSWORD", "HA-LOOP-TOKEN", "loop-user", "REFRESH-SECRET"):
            if needle in text:
                bad.append(f"'{needle}' in the supervisor's output")
        print(f"  {name}: child exit {result.get('run_rc')}, action {result.get('action')}, units "
              f"{result.get('units')}, guards rc {result.get('guards_rc')}, restore rc "
              f"{result.get('restore_rc')}, guards read back "
              f"{sorted(set(summary['final_guard_readbacks'].values()))}, units home {home}, HA "
              f"writes {len(fha.writes)}, sends {len(fake.sends)}, supervisor exit "
              f"{proc.returncode}, {time.monotonic() - started:.0f} s"
              + (f" -- FAILED: {bad}" if bad else " -- ok"))
        failures.extend(f"recovery {name}: {b}" for b in bad)
        return summary

    both = ["second_floor", "primary_bedroom"]
    await case("kill-after-guard-off", "guard", want_units=[])
    await case("kill-after-2nd-unit-post", "post", want_units=both)
    await case("kill-after-guard-off-no-login", "guard", login_down=True, want_units=[])
    # The cloud is down for the recovery: the guards must still come back on.
    await case("kill-after-2nd-unit-post-no-login", "post", login_down=True, want_units=both,
               want_exit=3, want_home=False)
    await case("frozen-after-2nd-unit-post", "post", sig=signal.SIGSTOP, stale="8",
               want_units=both)
    # The run aborts itself (exit 2, terminal status, nothing touched): nothing to do.
    dry = await case("dry-run-fails", None, login_down=True, apply=False, want_action="none")
    if dry["ha_writes_total"] or dry["cloud_sends_total"]:
        failures.append(f"recovery dry-run-fails: {dry['ha_writes_total']} HA writes, "
                        f"{dry['cloud_sends_total']} sends")
    clean = await case("clean-run", None, want_action="none")
    if clean["failsafe_left_in_ha"]:
        failures.append("recovery clean-run: the failsafe automation was not deleted")
    return failures


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("plan", "selftest", "listen", "run", "app", "restore",
                                     "guards"))
    ap.add_argument("out", nargs="?", default="lab")
    ap.add_argument("--apply", action="store_true", help="write; without it, read only")
    ap.add_argument("--units", default="second_floor,primary_bedroom")
    ap.add_argument("--optional", default="living_kitchen",
                    help="joins only if preflight and a probe command pass; reported apart")
    ap.add_argument("--phases", default="ab,t4,modes",
                    help="hacmp is not in the default: see README.md")
    ap.add_argument("--minutes", type=float, default=540)
    ap.add_argument("--listen-min", type=float, default=10)
    ap.add_argument("--seed", type=int, default=20261221)
    ap.add_argument("--blocks", type=int, default=10)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--hold-n", default=",".join(map(str, HOLD_N)),
                    help="phase hold: trials per unit for " + ", ".join(HOLD_ARMS))
    ap.add_argument("--burst-n", default=",".join(map(str, BURST_N)),
                    help="phase hold: burst trials per unit for " + ", ".join(BURST_ARMS))
    ap.add_argument("--ret-n", type=int, default=RET_N,
                    help="phase hold: mode returns per dwell on the other units")
    ap.add_argument("--foreign-limit", type=int, default=3,
                    help="stop after this many commands from another writer")
    ap.add_argument("--go", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "..", "app_go"))
    ap.add_argument("--go-wait", type=float, default=180, help="minutes to wait for the go file")
    ap.add_argument("--ha-sites", default=HA_SITES)
    ap.add_argument("--no-ha", action="store_true", help="listen mode only")
    ap.add_argument("--failsafe-hours", type=float, default=FAILSAFE_HOURS)
    args = ap.parse_args()
    args.units = [u for u in args.units.split(",") if u]
    args.optional = [u for u in args.optional.split(",") if u]
    args.phases = [p for p in args.phases.split(",") if p]
    args.hold_n = [int(v) for v in args.hold_n.split(",")]
    if len(args.hold_n) != len(HOLD_ARMS) or min(args.hold_n) < 0:
        sys.exit(f"--hold-n needs {len(HOLD_ARMS)} counts: " + ", ".join(HOLD_ARMS))
    args.burst_n = [int(v) for v in args.burst_n.split(",")]
    if len(args.burst_n) != len(BURST_ARMS) or min(args.burst_n) < 0:
        sys.exit(f"--burst-n needs {len(BURST_ARMS)} counts: " + ", ".join(BURST_ARMS))
    args.quiet, args.on_ready, args.on_run, args.on_task = False, None, None, None
    unknown = [u for u in args.units + args.optional if u not in UNITS] + [
        p for p in args.phases if p not in BUDGET]
    if unknown:
        sys.exit(f"unknown unit or phase: {unknown}")
    if args.mode == "plan":
        plan(args)
        return 0
    if args.mode == "selftest":
        return selftest(args)
    if args.mode == "app" and os.path.exists(args.go):
        sys.exit(f"the go file already exists; remove it first: {args.go}")
    clock = Clock()
    loop_url = os.environ.get("KUMO_LAB_LOOPBACK", "")
    if loop_url:   # the selftest's own server; nothing but 127.0.0.1 is accepted
        if not re.fullmatch(r"http://127\.0\.0\.1:\d+", loop_url):
            sys.exit("KUMO_LAB_LOOPBACK must be http://127.0.0.1:PORT")
        global BASE, SOCKET
        BASE, SOCKET = loop_url + "/v3", loop_url
        clock = Clock(scale=float(os.environ.get("KUMO_LAB_SCALE", "1")))
    run_id = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + args.mode
    if args.mode == "guards":   # Home Assistant only: no cloud, no credentials
        with open(args.ha_sites, encoding="utf-8") as fh:
            ha = RealHA(json.load(fh)["austin"], clock)
        try:
            return asyncio.run(guards_only(args, ha, clock, run_id))
        except BaseException as err:  # noqa: BLE001
            print(f"kumo_lab guards stopped: {type(err).__name__}", flush=True)
            return 3
    creds = json.loads(sys.stdin.read())
    if not (isinstance(creds, dict) and creds.get("username") and creds.get("password")):
        sys.exit("stdin must be JSON with username and password")
    ha = None
    if not (args.mode == "listen" and args.no_ha):
        with open(args.ha_sites, encoding="utf-8") as fh:
            ha = RealHA(json.load(fh)["austin"], clock)
    if args.mode == "listen":
        ha, args.optional = None, []
    cloud = RealCloud({"username": creds["username"], "password": creds["password"]}, clock)
    try:
        run = asyncio.run(live(args, cloud, ha, clock, run_id))
    except BaseException as err:  # noqa: BLE001  (never a traceback with a url in it)
        print(f"kumo_lab stopped outside the run: {type(err).__name__}. Units and guards may "
              "need `kumo_lab.py restore OUT --apply`.", flush=True)
        return 3
    return run.rc


if __name__ == "__main__":
    sys.exit(main())
