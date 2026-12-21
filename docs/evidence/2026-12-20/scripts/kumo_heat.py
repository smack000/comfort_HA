"""Heat mode: does a stale report arrive, and does any command end lost? (Compare cool.)

Austin Second Floor, heat mode, spHeat 15.5-19 C (room ~20.5 C: the unit does not heat).
Each trial sends a pattern, reads the record once a second for 20 s, then every 3 s to
+180 s after the last send, logging every Socket.IO event; then forces a fresh adapter
report. If the unit is not on the commanded spHeat, fresh reports are forced at +3, +6,
+10 and +15 min; if still wrong, the command is sent again once and checked the same way.
Credentials as JSON on stdin, never written anywhere. Usage: kumo_heat.py <out> <trials>

--- break-test docstring, kept for reference ---
Try to lose commands on purpose, then check whether they stay lost.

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
OUT, TRIALS = sys.argv[1], int(sys.argv[2])
START = int(sys.argv[3]) if len(sys.argv) > 3 else 0  # continue a run: trial index to start at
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
        JL.write(json.dumps({"t": datetime.datetime.now().isoformat(timespec="milliseconds"),
                             "kind": "push", "trial": trial[0], "payload": p},
                            default=str) + "\n")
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



def hs(rec):
    return (rec.get("operationMode"), rec.get("spHeat"))


async def main():
    creds = json.loads(sys.stdin.read())
    hard_stop = time.monotonic() + 170 * 60
    async with aiohttp.ClientSession() as session:
        site = json.load(open(SITES))
        site = site["austin"] if "austin" in site else site["sites"]["austin"]

        async def ha(service, data):
            d, s = service.split(".")
            async with session.post(f"{site['url']}/api/services/{d}/{s}",
                                    headers={"Authorization": f"Bearer {site['token']}"},
                                    json=data) as r:
                emit("ha_call", service=service, status=r.status)

        async def ha_state(entity):
            async with session.get(f"{site['url']}/api/states/{entity}",
                                   headers={"Authorization": f"Bearer {site['token']}"}) as r:
                e = await r.json()
            emit("ha_state", entity=entity, state=e.get("state"))
            return e

        k = Kumo(session, creds)
        await k.login()
        listener = await k.connect_listener()
        await ha("automation.turn_off", {"entity_id": GUARD})
        g = await ha_state(GUARD)
        if g.get("state") != "off":
            emit("abort", why="guard did not turn off")
            await listener.disconnect()
            return

        values = [16.5, 18, 15.5, 17.5, 19, 16, 18.5, 17]
        patterns = ["single", "pair5", "single", "pair20", "mode", "pair1", "single",
                    "pair10", "mode1", "pair5"]
        stats = {"trials": 0, "reports": 0, "stale_reports": 0, "stale_trials": 0,
                 "stale_last": 0, "stayed_lost": 0, "recovered": 0,
                 "resend_fixed": 0, "resend_failed": 0}
        history = []  # spHeat values held or sent before, newest last

        async def settle_check(target, why, at_minutes):
            t0 = time.monotonic()
            for m in at_minutes:
                await asyncio.sleep(max(0, t0 + m * 60 - time.monotonic()))
                p = await k.fresh_report(f"{why} +{m}min")
                p = await quiet(target, set(), f"{why} +{m}min", secs=20) or p
                if p is not None and p.get("spHeat") == target:
                    return True, m
            return False, at_minutes[-1]

        async def watch(target, sends, older):
            """Fast reads to +180 s after the last send; classify every new report."""
            last_send = sends[-1]
            upd0 = None
            seen = set()
            stale = []
            t_end = last_send + 180
            first = True
            while time.monotonic() < t_end:
                now = time.monotonic()
                rec = await k.read()
                el = round(time.monotonic() - last_send, 1)
                u = rec.get("updatedAt")
                if first:
                    upd0, first = u, False
                if u and u != upd0 and u not in seen:
                    seen.add(u)
                    stats["reports"] += 1
                    v = rec.get("spHeat")
                    kind = ("ok" if v == target and rec.get("operationMode") == "heat"
                            else "stale" if v in older else "other")
                    if kind == "stale":
                        stale.append(el)
                        stats["stale_reports"] += 1
                    emit("report_read", at=el, mode=rec.get("operationMode"), spHeat=v,
                         spCool=rec.get("spCool"), upd=u[11:23], cls=kind,
                         rv=rec.get("realValues", "MISSING"))
                else:
                    emit("read", at=el, mode=rec.get("operationMode"),
                         spHeat=rec.get("spHeat"), upd=(u or "")[11:23],
                         rv=rec.get("realValues", "MISSING"))
                step = 1 if el < 20 else 3
                await asyncio.sleep(max(0, now + step - time.monotonic()))
            return rec, stale

        async def quiet(target, older, why, secs=30):
            """Read once a second with nothing sent; log every new report."""
            t0 = time.monotonic()
            first = await k.read()
            seen = {first.get("updatedAt")}
            rec = first
            while time.monotonic() < t0 + secs:
                await asyncio.sleep(1)
                rec = await k.read()
                u = rec.get("updatedAt")
                if u and u not in seen:
                    seen.add(u)
                    v = rec.get("spHeat")
                    kind = ("ok" if v == target and rec.get("operationMode") == "heat"
                            else "stale" if v in older else "other")
                    if kind == "stale":
                        stats["stale_reports"] += 1
                        stats["stale_after_force"] = stats.get("stale_after_force", 0) + 1
                    emit("quiet_report", why=why, at=round(time.monotonic() - t0, 1),
                         mode=rec.get("operationMode"), spHeat=v, upd=u[11:23], cls=kind,
                         rv=rec.get("realValues", "MISSING"))
            emit("quiet_end", why=why, mode=rec.get("operationMode"), spHeat=rec.get("spHeat"),
                 upd=(rec.get("updatedAt") or "")[11:23], rv=rec.get("realValues", "MISSING"))
            return rec

        try:
            # Put the unit in heat first (also a "mode into heat" observation).
            trial[0] = f"T0 setup{' (continued run)' if START else ''}"
            first_rec = await k.read()
            history.append(first_rec.get("spHeat"))
            await k.send({"operationMode": "heat", "spHeat": 17})
            history.append(17)
            await watch(17, [time.monotonic()], set(history[:-1]))
            n = START
            while n < TRIALS and time.monotonic() < hard_stop:
                pattern = patterns[n % len(patterns)]
                a = values[n % len(values)]
                b = values[(n + 3) % len(values)]
                n += 1
                trial[0] = f"H{n} {pattern}"
                emit("trial_start", a=a, b=b)
                if pattern == "single":
                    steps = [(0, {"spHeat": b})]
                elif pattern in ("mode", "mode1"):
                    await k.send({"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5})
                    history.append(15.5)
                    await asyncio.sleep(40)
                    if pattern == "mode":
                        steps = [(0, {"operationMode": "heat", "spHeat": a}), (5, {"spHeat": b})]
                    else:
                        steps = [(0, {"operationMode": "heat", "spHeat": b})]
                else:
                    gap = int(pattern[4:])
                    steps = [(0, {"spHeat": a}), (gap, {"spHeat": b})]
                target = b
                older = set(history) | {c["spHeat"] for _, c in steps[:-1]}
                older.discard(target)
                t0 = time.monotonic()
                sends = []
                for delay, cmd in steps:
                    await asyncio.sleep(max(0, t0 + delay - time.monotonic()))
                    await k.send(cmd)
                    sends.append(time.monotonic())
                    history.append(cmd["spHeat"])
                rec, stale = await watch(target, sends, older)
                stats["trials"] += 1
                if stale:
                    stats["stale_trials"] += 1
                stale_last = rec.get("spHeat") != target or rec.get("operationMode") != "heat"
                p = await k.fresh_report("after 180 s")
                # Added after H11 (a report 5 s after a forced request, with nothing
                # sent, showed an older spHeat): read 30 s more with nothing sent and
                # judge on the last record, not on the pushed copy.
                q = await quiet(target, older, "quiet after force")
                if q:
                    p = q
                fresh_ok = p is not None and p.get("spHeat") == target and p.get("operationMode") == "heat"
                emit("check", target=target, last_read=hs(rec), fresh=p and hs(p),
                     stale_at=stale, stale_last=stale_last, fresh_ok=fresh_ok)
                if fresh_ok and not stale_last:
                    continue
                stats["stale_last"] += 1
                ok, m = (True, 3) if fresh_ok else await settle_check(
                    target, "lost?", [3, 6, 10, 15])
                if ok:
                    stats["recovered"] += 1
                    emit("verdict", result=f"slow, corrected by +{m} min")
                    continue
                stats["stayed_lost"] += 1
                emit("verdict", result="LOST: still wrong 15 min after")
                trial[0] = f"H{n} resend"
                await k.send({"spHeat": target})
                await asyncio.sleep(120)
                ok2, _ = await settle_check(target, "after resend", [0, 3, 6])
                stats["resend_fixed" if ok2 else "resend_failed"] += 1
                emit("verdict", result=f"resend {'fixed it' if ok2 else 'did NOT fix it'}")
        finally:
            trial[0] = "restore"
            p = None
            for attempt in range(3):
                await k.send({"operationMode": "auto", "spHeat": 15.5, "spCool": 26.5})
                await asyncio.sleep(120)
                p = await k.fresh_report(f"restore check {attempt + 1}")
                if p is not None and p.get("operationMode") in ("auto", "autoHeat", "autoCool") \
                        and sp(p) == (15.5, 26.5):
                    break
            await ha("automation.turn_on", {"entity_id": GUARD})
            await ha_state(GUARD)
            emit("end", stats=stats, final=p and (p.get("operationMode"), sp(p)))
            await listener.disconnect()


asyncio.run(main())
