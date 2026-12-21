"""Second Kumo Cloud session: fast reads, every push event, forced adapter reports.

Reads {"username","password"} as JSON on stdin (never written anywhere).
Unit: Austin Second Floor. Setpoints stay in a 60-80 F band; the room is ~70 F,
so the unit does not run. Writes go straight to the cloud (POST send-command),
bypassing Home Assistant, so gaps under 5 s are possible.

Output: <out>.log (readable) and <out>.jsonl (every event).
Usage: kumo_probe.py <out> [smoke]
"""
import asyncio
import base64
import datetime
import json
import sys
import time

import aiohttp
import socketio

BASE = "https://app-prod.kumocloud.com/v3"
SOCKET = "https://socket-prod.kumocloud.com"
APPV = "3.2.4"
SERIAL = "SECOND_FLOOR"  # Second Floor
GUARD = "automation.thermostat_vacation_restore_heat_cool_on_reconnect"
SITES = "ha_sites.json"
WATCH_FIELDS = ("operationMode", "power", "spHeat", "spCool", "spAuto", "fanSpeed",
                "airDirection", "roomTemp", "updatedAt", "connected", "statusDisplay",
                "previousOperationMode", "lastStatusChangeAt", "scheduleOwner",
                "scheduleHoldEndTime", "unusualFigures", "twoFiguresCode", "runTest")

OUT = sys.argv[1]
SMOKE = len(sys.argv) > 2 and sys.argv[2] == "smoke"
LOG = open(OUT + ".log", "a", buffering=1, encoding="utf-8")
JL = open(OUT + ".jsonl", "a", buffering=1, encoding="utf-8")
T0 = time.monotonic()
trial = ["setup"]


def emit(kind, **data):
    t = datetime.datetime.now()
    rec = {"t": t.isoformat(timespec="milliseconds"), "kind": kind, "trial": trial[0], **data}
    JL.write(json.dumps(rec, default=str) + "\n")
    short = " ".join(f"{k}={v}" for k, v in data.items())
    line = f"{t:%H:%M:%S.%f}"[:-3] + f" [{trial[0]}] {kind} {short}"
    LOG.write(line[:1500] + "\n")
    print(line[:300], flush=True)


class Kumo:
    def __init__(self, session, creds):
        self.s = session
        self.creds = creds
        self.token = None
        self.refresh = None
        self.user = None
        self.last_record = None
        self.reads = 0

    def headers(self):
        return {"x-app-version": APPV, "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json"}

    async def login(self):
        async with self.s.post(f"{BASE}/login", json={**self.creds, "appVersion": APPV},
                               headers={"x-app-version": APPV,
                                        "Content-Type": "application/json"}) as r:
            r.raise_for_status()
            res = await r.json()
        tok = res.get("token", {})
        self.token, self.refresh = tok.get("access"), tok.get("refresh")
        payload = self.token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        self.user = claims.get("id")
        emit("login", keys=sorted(res), claim_keys=sorted(claims),
             exp_in=int(claims.get("exp", 0) - time.time()))

    async def read(self, why=""):
        t = time.monotonic()
        for attempt in range(3):
            async with self.s.get(f"{BASE}/devices/{SERIAL}", headers=self.headers()) as r:
                if r.status == 401:
                    await self.login()
                    continue
                if r.status == 429:
                    emit("read_429", retry_after=r.headers.get("Retry-After"))
                    await asyncio.sleep(30)
                    continue
                r.raise_for_status()
                rec = await r.json()
                break
        else:
            emit("read_failed")
            return None
        self.reads += 1
        cur = {k: rec.get(k) for k in WATCH_FIELDS}
        if self.last_record is None:
            emit("read_full", record=rec)
            unknown = sorted(set(rec) - set(WATCH_FIELDS))
            emit("read_other_keys", keys=unknown)
        if cur != self.last_record:
            changed = {k: v for k, v in cur.items()
                       if self.last_record is None or self.last_record.get(k) != v}
            emit("read", why=why, ms=int((time.monotonic() - t) * 1000), changed=changed)
            self.last_record = cur
        return cur

    async def send(self, commands):
        t = time.monotonic()
        async with self.s.post(f"{BASE}/devices/send-command", headers=self.headers(),
                               json={"deviceSerial": SERIAL, "commands": commands}) as r:
            body = await r.text()
            emit("send", commands=commands, status=r.status,
                 ms=int((time.monotonic() - t) * 1000), body=body[:200])


async def ha(session, service, data):
    site = json.load(open(SITES))
    site = site["austin"] if "austin" in site else site["sites"]["austin"]
    domain, svc = service.split(".")
    async with session.post(f"{site['url']}/api/services/{domain}/{svc}",
                            headers={"Authorization": f"Bearer {site['token']}"},
                            json=data) as r:
        emit("ha_call", service=service, data=data, status=r.status)


async def main():
    creds = json.loads(sys.stdin.read())
    async with aiohttp.ClientSession() as session:
        k = Kumo(session, creds)
        await k.login()

        sio = socketio.AsyncClient(reconnection=True, logger=False, engineio_logger=False,
                                   handle_sigint=False)

        @sio.on("*")
        async def any_event(event, *args):
            emit("push", event=event, payload=args[0] if len(args) == 1 else args)

        @sio.event
        async def connect():
            emit("socket_connected")

        @sio.event
        async def disconnect(*a):
            emit("socket_disconnected", why=a)

        await sio.connect(SOCKET, headers={"Authorization": f"Bearer {k.token}"},
                          auth={"token": k.token}, transports=["websocket", "polling"])
        await sio.emit("subscribe", ("", k.user))
        await sio.emit("subscribe", SERIAL)
        await sio.emit("device_status", SERIAL)

        async def force(why):
            emit("force_adapter_request", why=why)
            await sio.emit("force_adapter_request", (SERIAL, "iuStatus"))

        async def watch(seconds, fast=20, fast_step=1.0, slow_step=3.0, forces=()):
            """Read 1/s for `fast` s, then every slow_step; force reports at `forces` s."""
            start = time.monotonic()
            pending = sorted(forces)
            while (el := time.monotonic() - start) < seconds:
                if pending and el >= pending[0]:
                    await force(f"+{pending.pop(0)}s")
                await k.read(f"+{el:.1f}s")
                await asyncio.sleep(fast_step if el < fast else slow_step)

        async def run(name, steps, seconds=120, forces=()):
            """steps: (delay_s, commands); reads run alongside."""
            trial[0] = name
            emit("trial_start")
            await k.read("before")
            reader = asyncio.create_task(watch(seconds, forces=forces))
            start = time.monotonic()
            for delay, commands in steps:
                await asyncio.sleep(max(0, start + delay - time.monotonic()))
                await k.send(commands)
                await k.read("right after send")
            await reader
            emit("trial_end", reads=k.reads)

        if len(sys.argv) > 2 and sys.argv[2] == "listen":
            minutes = float(sys.argv[3]) if len(sys.argv) > 3 else 30
            trial[0] = "listen"
            emit("listen_start", minutes=minutes)
            end = time.monotonic() + minutes * 60
            while time.monotonic() < end:
                await k.read("listen")
                await asyncio.sleep(1.0)
            emit("listen_end", reads=k.reads)
            await sio.disconnect()
            return

        if SMOKE:
            await force("smoke")
            await watch(20)
            emit("smoke_done", reads=k.reads)
            await sio.disconnect()
            return

        await ha(session, "automation.turn_off", {"entity_id": GUARD})
        A = {"operationMode": "auto"}
        try:
            await run("prep", [(0, {**A, "spHeat": 15.5, "spCool": 26.5})], 60)
            # APP: no command from us; Jack changes the setpoint in the Comfort app.
            trial[0] = "APP window (Jack changes it in the Comfort app)"
            emit("trial_start", note="APP window open")
            await watch(300, fast=300, fast_step=1.0)
            emit("trial_end", note="APP window closed")
            await run("prep2", [(0, {**A, "spHeat": 15.5, "spCool": 26.5})], 60)
            # E1: one setpoint command, reads 1/s; forced reports later on.
            for i, (h, c) in enumerate([(16.5, 25.5), (17, 25), (16, 26), (17.5, 24.5)]):
                await run(f"E1.{i+1} single {h}/{c}", [(0, {"spHeat": h, "spCool": c})],
                          100, forces=(30, 60))
            # E2: two commands `gap` s apart, different values; the second must win.
            pairs = [((16.5, 25.5), (17.5, 24.5)), ((16, 26), (17, 25))]
            for i, gap in enumerate([1, 3, 5, 10, 20, 1, 5]):
                a, b = pairs[i % 2]
                await run(f"E2.{i+1} gap{gap} {a} then {b}",
                          [(0, {"spHeat": a[0], "spCool": a[1]}),
                           (gap, {"spHeat": b[0], "spCool": b[1]})], 120, forces=(45, 90))
            # E3: one command, forced adapter reports early.
            for i, (h, c) in enumerate([(16.5, 25.5), (15.5, 26.5)]):
                await run(f"E3.{i+1} single {h}/{c} forced", [(0, {"spHeat": h, "spCool": c})],
                          80, forces=(2, 5, 10, 20, 40))
            # E4: the lost-command pattern: heat, then auto carrying the old
            # setpoints, then new setpoints 5 s later.
            for i, (h, c) in enumerate([(17, 25), (16.5, 25.5), (17.5, 24.5)]):
                await run(f"E4.{i+1} prep heat", [(0, {"operationMode": "heat"})], 45)
                old = k.last_record or {}
                await run(f"E4.{i+1} auto+old then {h}/{c}",
                          [(0, {**A, "spHeat": old.get("spHeat"), "spCool": old.get("spCool")}),
                           (5, {"spHeat": h, "spCool": c})], 180, forces=(60, 120))
            # E5: cool mode, so spCool is the unit's setpoint and spHeat the
            # stored one (the reverse of auto/autoHeat). Room ~21 C: no cooling.
            await run("E5 prep cool", [(0, {"operationMode": "cool", "spHeat": 15.5,
                                             "spCool": 26.5})], 45)
            for i, (h, c) in enumerate([(16.5, 25.5), (17, 25.5), (16, 26), (17.5, 26.5)]):
                await run(f"E5.{i+1} cool single {h}/{c}", [(0, {"spHeat": h, "spCool": c})],
                          100, forces=(30, 60))
        finally:
            trial[0] = "restore"
            await k.send({**A, "spHeat": 15.5, "spCool": 26.5})
            await asyncio.sleep(60)
            await k.read("restore")
            await ha(session, "climate.set_temperature",
                     {"entity_id": "climate.second_floor", "hvac_mode": "heat_cool",
                      "target_temp_low": 60, "target_temp_high": 80})
            await asyncio.sleep(30)
            await ha(session, "automation.turn_on", {"entity_id": GUARD})
            emit("end", reads=k.reads)
            await sio.disconnect()


asyncio.run(main())
