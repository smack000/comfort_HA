"""Live behaviour probe, Austin Second Floor (vacation on, house empty).

Records the integration's raw unit record (no pending overlay) once a second
from HA's device diagnostics: a local read, no cloud request. Writes go through
HA services, as automations do. All setpoints stay in a 60-80 F band, so the
unit (room ~70 F) does not run. The guard automation is off during the run and
back on at the end; the unit ends at heat_cool 60/80.

Output: probe.log (readable) and probe.jsonl (one event per line, for analysis).
"""
import datetime
import json
import sys
import threading
import time

import requests

SITES = r"ha_sites.json"
site = json.load(open(SITES))
site = site["austin"] if "austin" in site else site["sites"]["austin"]
URL, TOKEN = site["url"], site["token"]
H = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
ENT = "climate.second_floor"
GUARD = "automation.thermostat_vacation_restore_heat_cool_on_reconnect"
DIAG = (
    f"{URL}/api/diagnostics/config_entry/<ha-entry-id>"
    "/device/<ha-device-id>"
)
FIELDS = ("operationMode", "power", "spHeat", "spCool", "updatedAt", "connected", "roomTemp")
OUT = sys.argv[1]
LOG = open(OUT + ".log", "a", buffering=1, encoding="utf-8")
JL = open(OUT + ".jsonl", "a", buffering=1, encoding="utf-8")
lock = threading.Lock()
stop = threading.Event()
trial_name = ["setup"]


def now():
    return datetime.datetime.now()


def emit(kind, **data):
    t = now()
    rec = {"t": t.isoformat(timespec="milliseconds"), "kind": kind, "trial": trial_name[0], **data}
    with lock:
        JL.write(json.dumps(rec) + "\n")
        line = f"{t:%H:%M:%S.%f}"[:-3] + f" [{trial_name[0]}] {kind} " + " ".join(
            f"{k}={v}" for k, v in data.items()
        )
        LOG.write(line + "\n")
        print(line, flush=True)


def recorder():
    last = None
    while not stop.is_set():
        try:
            d = requests.get(DIAG, headers=H, timeout=10).json()
            dd = d.get("data", d).get("device_data", {})
            rec = {k: dd.get(k) for k in FIELDS}
            if rec != last:
                emit("record", **rec)
                last = rec
        except Exception as e:  # keep recording
            emit("record_error", error=str(e)[:100])
        stop.wait(1.0)


def call(domain, service, data):
    t = time.time()
    try:
        r = requests.post(
            f"{URL}/api/services/{domain}/{service}", headers=H, json=data, timeout=180
        )
        emit("call", service=f"{domain}.{service}", data=data, status=r.status_code,
             secs=round(time.time() - t, 1))
    except Exception as e:
        emit("call_error", service=f"{domain}.{service}", data=data, error=str(e)[:100])


def call_async(domain, service, data):
    th = threading.Thread(target=call, args=(domain, service, data))
    th.start()
    return th


def heat_cool(low, high):
    return ("climate", "set_temperature", {"entity_id": ENT, "hvac_mode": "heat_cool",
                                           "target_temp_low": low, "target_temp_high": high})


def temps(low, high):
    return ("climate", "set_temperature", {"entity_id": ENT,
                                           "target_temp_low": low, "target_temp_high": high})


def settle(seconds):
    time.sleep(seconds)


def trial(name, steps, watch=150):
    """steps: list of (delay_from_trial_start, (domain, service, data))."""
    trial_name[0] = name
    emit("trial_start")
    t0 = time.time()
    threads = []
    for delay, (d, s, data) in steps:
        wait = t0 + delay - time.time()
        if wait > 0:
            time.sleep(wait)
        threads.append(call_async(d, s, data))
    for th in threads:
        th.join()
    time.sleep(max(0, t0 + watch - time.time()))
    emit("trial_end")


def main():
    rec = threading.Thread(target=recorder, daemon=True)
    rec.start()
    call("automation", "turn_off", {"entity_id": GUARD})
    try:
        # Start from a known state, distinct from every value used below.
        trial("prep", [(0, heat_cool(60, 80))], watch=90)

        # A: one setpoint command each, baseline.
        for i, (lo, hi) in enumerate([(61, 79), (62, 78), (63, 77), (64, 76)]):
            trial(f"A{i+1} single {lo}/{hi}", [(0, temps(lo, hi))])

        # B: two setpoint commands; the second issued `gap` s after the first
        # (the integration spaces sends >= 5 s). Final must be the second.
        values = [(61, 79), (62, 78), (63, 77), (64, 76), (65, 75), (60, 80)]
        gaps = [0, 3, 8, 12, 20, 30, 45, 0, 8, 20]
        for i, gap in enumerate(gaps):
            a = values[i % len(values)]
            b = values[(i + 3) % len(values)]
            trial(f"B{i+1} gap{gap} {a[0]}/{a[1]} then {b[0]}/{b[1]}",
                  [(0, temps(*a)), (gap if gap else 0.05, temps(*b))])

        # C: the lost-command pattern: heat, then heat_cool (copies setpoints)
        # and new setpoints at once. D: the same with one combined call.
        for i, (lo, hi) in enumerate([(62, 78), (64, 76), (61, 79)]):
            trial(f"C{i+1} prep heat", [(0, ("climate", "set_hvac_mode",
                                              {"entity_id": ENT, "hvac_mode": "heat"}))], watch=60)
            trial(f"C{i+1} heat_cool then {lo}/{hi}",
                  [(0, ("climate", "set_hvac_mode", {"entity_id": ENT, "hvac_mode": "heat_cool"})),
                   (0.05, temps(lo, hi))])
        for i, (lo, hi) in enumerate([(63, 77), (65, 75)]):
            trial(f"D{i+1} prep heat", [(0, ("climate", "set_hvac_mode",
                                              {"entity_id": ENT, "hvac_mode": "heat"}))], watch=60)
            trial(f"D{i+1} combined heat_cool {lo}/{hi}", [(0, heat_cool(lo, hi))])
    finally:
        trial_name[0] = "restore"
        call(*heat_cool(60, 80))
        time.sleep(120)
        call("automation", "turn_on", {"entity_id": GUARD})
        g = requests.get(f"{URL}/api/states/{GUARD}", headers=H, timeout=30).json()["state"]
        s = requests.get(f"{URL}/api/states/{ENT}", headers=H, timeout=30).json()
        emit("end", guard=g, state=s["state"], low=s["attributes"].get("target_temp_low"),
             high=s["attributes"].get("target_temp_high"))
        stop.set()


main()
