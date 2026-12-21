"""Try to lose commands on purpose, then check whether they stay lost.

Austin Second Floor, heat_cool (Kumo Auto), setpoints in a 60-80 F band (room ~21 C, the
unit does not run). Credentials as JSON on stdin, never written anywhere.

Each trial sends a pattern (single, pair at a gap, mode change then setpoints), watches
120 s, then forces a fresh adapter report (a new Socket.IO connection running the app's
open sequence: subscribe, device_status, force_adapter_request). If the unit is not on the
commanded values ("lost candidate"), fresh reports are forced at +3, +6, +10 and +15 min
or until it corrects; if it is still wrong at the end, the command is sent again once and
checked the same way (does a resend fix it?).

Output: <out>.log, <out>.jsonl. Usage: kumo_break.py <out> <minutes>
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
SERIAL = "SECOND_FLOOR"
GUARD = "automation.thermostat_vacation_restore_heat_cool_on_reconnect"
SITES = "ha_sites.json"
OUT, MINUTES = sys.argv[1], float(sys.argv[2])
LOG = open(OUT + ".log", "a", buffering=1, encoding="utf-8")
JL = open(OUT + ".jsonl", "a", buffering=1, encoding="utf-8")
trial = ["setup"]


def emit(kind, **data):
    t = datetime.datetime.now()
    JL.write(json.dumps({"t": t.isoformat(timespec="milliseconds"), "kind": kind,
                         "trial": trial[0], **data}, default=str) + "\n")
    line = f"{t:%H:%M:%S.%f}"[:-3] + f" [{trial[0]}] {kind} " + " ".join(
        f"{k}={v}" for k, v in data.items())
    LOG.write(line[:600] + "\n")
    print(line[:300], flush=True)


def sp(rec):
    return (rec.get("spHeat"), rec.get("spCool"))


class Kumo:
    def __init__(self, s, creds):
        self.s, self.creds = s, creds
        self.token = self.user = None
        self.reports = []  # (monotonic, payload) for every new updatedAt seen by push
        self.last_upd = None

    def h(self):
        return {"x-app-version": APPV, "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json"}

    async def login(self):
        async with self.s.post(f"{BASE}/login", json={**self.creds, "appVersion": APPV},
                               headers={"x-app-version": APPV,
                                        "Content-Type": "application/json"}) as r:
            r.raise_for_status()
            res = await r.json()
        self.token = res["token"]["access"]
        self.login_at = time.monotonic()
        p = self.token.split(".")[1]
        self.user = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))["id"]
        emit("login")

    async def read(self):
        for _ in range(3):
            async with self.s.get(f"{BASE}/devices/{SERIAL}", headers=self.h()) as r:
                if r.status == 401:
                    await self.login()
                    continue
                if r.status == 429:
                    emit("read_429")
                    await asyncio.sleep(30)
                    continue
                r.raise_for_status()
                return await r.json()
        return {}

    async def send(self, commands):
        if time.monotonic() - self.login_at > 10 * 60:
            await self.login()
        async with self.s.post(f"{BASE}/devices/send-command", headers=self.h(),
                               json={"deviceSerial": SERIAL, "commands": commands}) as r:
            emit("send", commands=commands, status=r.status)
            if r.status == 401:
                await self.login()
                await self.send(commands)

    def on_update(self, p):
        if not isinstance(p, dict) or p.get("deviceSerial") != SERIAL:
            return
        u = p.get("updatedAt")
        if u and u != self.last_upd:
            self.last_upd = u
            self.reports.append((time.monotonic(), p))
            emit("report", mode=p.get("operationMode"), sp=sp(p), upd=u[11:23])

    async def connect_listener(self):
        sio = socketio.AsyncClient(reconnection=True, logger=False, engineio_logger=False,
                                   handle_sigint=False)

        @sio.on("device_update")
        async def _u(p=None, *a):
            self.on_update(p)

        @sio.on("*")
        async def _any(event, *a):
            if event not in ("device_update",):
                emit("event", event=event, payload=str(a)[:200])

        await sio.connect(SOCKET, headers={"Authorization": f"Bearer {self.token}"},
                          auth={"token": self.token}, transports=["websocket", "polling"])
        await sio.emit("subscribe", ("", self.user))
        await sio.emit("subscribe", SERIAL)
        return sio

    async def fresh_report(self, why, timeout=15):
        """The app's open sequence on a new connection; wait for a new report."""
        if time.monotonic() - self.login_at > 10 * 60:
            await self.login()
        before = len(self.reports)
        start = time.monotonic()
        sio = socketio.AsyncClient(reconnection=False, logger=False, engineio_logger=False,
                                   handle_sigint=False)
        got = asyncio.Event()

        @sio.on("device_update")
        async def _u(p=None, *a):
            self.on_update(p)
            if len(self.reports) > before:
                got.set()

        try:
            await sio.connect(SOCKET, headers={"Authorization": f"Bearer {self.token}"},
                              auth={"token": self.token}, transports=["websocket", "polling"])
            await sio.emit("subscribe", ("", self.user))
            await sio.emit("subscribe", SERIAL)
            await sio.emit("device_status", SERIAL)
            await sio.emit("force_adapter_request", (SERIAL, "iuStatus"))
            try:
                await asyncio.wait_for(got.wait(), timeout)
            except asyncio.TimeoutError:
                pass
        finally:
            await sio.disconnect()
        new = self.reports[before:]
        if new:
            p = new[-1][1]
            emit("fresh", why=why, ok=True, secs=round(time.monotonic() - start, 1),
                 mode=p.get("operationMode"), sp=sp(p), upd=p.get("updatedAt", "")[11:23])
            return p
        emit("fresh", why=why, ok=False)
        return None


async def main():
    creds = json.loads(sys.stdin.read())
    deadline = time.monotonic() + MINUTES * 60
    async with aiohttp.ClientSession() as session:
        site = json.load(open(SITES))
        site = site["austin"] if "austin" in site else site["sites"]["austin"]

        async def ha(service, data):
            d, s = service.split(".")
            async with session.post(f"{site['url']}/api/services/{d}/{s}",
                                    headers={"Authorization": f"Bearer {site['token']}"},
                                    json=data) as r:
                emit("ha_call", service=service, status=r.status)

        k = Kumo(session, creds)
        await k.login()
        listener = await k.connect_listener()
        await ha("automation.turn_off", {"entity_id": GUARD})

        values = [(16.5, 25.5), (17.5, 24.5), (16, 26), (17, 25), (18, 24), (15.5, 26.5)]
        patterns = ["single", "pair5", "single", "pair20", "mode", "single", "pair1", "pair10"]
        stats = {"trials": 0, "stale_last": 0, "stayed_lost": 0, "recovered": 0,
                 "resend_fixed": 0, "resend_failed": 0}
        n = 0

        async def settle_check(target, why, at_minutes):
            """Fresh reports at the given minutes (from now) until one shows target."""
            t0 = time.monotonic()
            for m in at_minutes:
                await asyncio.sleep(max(0, t0 + m * 60 - time.monotonic()))
                p = await k.fresh_report(f"{why} +{m}min")
                if p is not None and sp(p) == target:
                    return True, m
            return False, at_minutes[-1]

        try:
            while time.monotonic() < deadline - 4 * 60:
                pattern = patterns[n % len(patterns)]
                a = values[n % len(values)]
                b = values[(n + 2) % len(values)]
                n += 1
                trial[0] = f"T{n} {pattern}"
                emit("trial_start", a=a, b=b)
                if pattern == "single":
                    steps = [(0, {"spHeat": b[0], "spCool": b[1]})]
                elif pattern == "mode":
                    await k.send({"operationMode": "heat"})
                    await asyncio.sleep(40)
                    steps = [(0, {"operationMode": "auto", "spHeat": a[0], "spCool": a[1]}),
                             (5, {"spHeat": b[0], "spCool": b[1]})]
                else:
                    gap = int(pattern[4:])
                    steps = [(0, {"spHeat": a[0], "spCool": a[1]}),
                             (gap, {"spHeat": b[0], "spCool": b[1]})]
                target = b
                t0 = time.monotonic()
                for delay, cmd in steps:
                    await asyncio.sleep(max(0, t0 + delay - time.monotonic()))
                    await k.send(cmd)
                last_send = time.monotonic()
                await asyncio.sleep(120)
                last = k.reports[-1][1] if k.reports else {}
                stale_last = sp(last) != target
                p = await k.fresh_report("after 120 s")
                fresh_ok = p is not None and sp(p) == target
                stats["trials"] += 1
                emit("check", target=target, last_report=sp(last), fresh=p and sp(p),
                     stale_last=stale_last, fresh_ok=fresh_ok)
                if fresh_ok and not stale_last:
                    continue
                stats["stale_last"] += 1
                ok, m = (True, 2) if fresh_ok else await settle_check(
                    target, "lost?", [3, 6, 10, 15])
                if ok:
                    stats["recovered"] += 1
                    emit("verdict", result=f"slow, corrected by +{m} min")
                    continue
                stats["stayed_lost"] += 1
                emit("verdict", result="LOST: still wrong 15 min after")
                trial[0] = f"T{n} resend"
                await k.send({"spHeat": target[0], "spCool": target[1]})
                await asyncio.sleep(120)
                ok2, m2 = await settle_check(target, "after resend", [0, 3, 6])
                stats["resend_fixed" if ok2 else "resend_failed"] += 1
                emit("verdict", result=f"resend {'fixed it' if ok2 else 'did NOT fix it'}")
                if time.monotonic() >= deadline - 4 * 60:
                    break
        finally:
            trial[0] = "restore"
            await k.send({"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5})
            await asyncio.sleep(120)
            p = await k.fresh_report("restore check")
            if p is None or sp(p) != (15.5, 26.5):
                await k.send({"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5})
                await asyncio.sleep(120)
                p = await k.fresh_report("restore check 2")
            await ha("automation.turn_on", {"entity_id": GUARD})
            emit("end", stats=stats, final=p and sp(p))
            await listener.disconnect()


asyncio.run(main())
