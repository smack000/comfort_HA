"""Reproduce the lost-setpoint-after-mode-change at Austin, Second Floor.

Each trial: put the unit in heat, let it settle, then send heat_cool (which
copies the current setpoints) and new setpoints `gap` seconds later.
gap 0 = both calls at once; the integration's queue spaces them 5 s apart,
as in the real Dec 14 / Dec 18 cases. Control: one combined call.
"""
import json, threading, time, datetime, sys
import requests

SITES = r"ha_sites.json"
site = json.load(open(SITES))
site = site["austin"] if "austin" in site else site["sites"]["austin"]
URL, TOKEN = site["url"], site["token"]
H = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
ENT = "climate.second_floor"
GUARD = "automation.thermostat_vacation_restore_heat_cool_on_reconnect"
LOG = open(sys.argv[1], "a", buffering=1, encoding="utf-8")


def log(msg):
    line = f"{datetime.datetime.now():%H:%M:%S.%f}"[:-3] + " " + msg
    print(line, flush=True)
    LOG.write(line + "\n")


def call(domain, service, data):
    t = time.time()
    try:
        r = requests.post(f"{URL}/api/services/{domain}/{service}", headers=H, json=data, timeout=180)
        log(f"  {domain}.{service} {data} -> {r.status_code} in {time.time()-t:.1f}s {r.text[:120] if r.status_code != 200 else ''}")
    except Exception as e:
        log(f"  {domain}.{service} {data} -> EXC {e}")


def state():
    s = requests.get(f"{URL}/api/states/{ENT}", headers=H, timeout=30).json()
    a = s["attributes"]
    return f"{s['state']} {a.get('target_temp_low')}/{a.get('target_temp_high')} t={a.get('temperature')}"


def watch(seconds, step=10):
    end = time.time() + seconds
    while time.time() < end:
        log(f"    state {state()}")
        time.sleep(step)


def to_heat():
    log("precondition: heat")
    call("climate", "set_hvac_mode", {"entity_id": ENT, "hvac_mode": "heat"})
    watch(60, 15)


def trial(name, gap, low, high):
    to_heat()
    log(f"TRIAL {name}: heat_cool, then {low}/{high} at +{gap}s")
    a = threading.Thread(target=call, args=("climate", "set_hvac_mode", {"entity_id": ENT, "hvac_mode": "heat_cool"}))
    b = threading.Thread(target=call, args=("climate", "set_temperature",
                                            {"entity_id": ENT, "target_temp_low": low, "target_temp_high": high}))
    a.start()
    time.sleep(gap if gap else 0.05)
    b.start()
    a.join(); b.join()
    watch(180, 10)
    log(f"RESULT {name}: final {state()} (wanted heat_cool {low}/{high})")


def combined(name, low, high):
    to_heat()
    log(f"TRIAL {name}: one call heat_cool {low}/{high}")
    call("climate", "set_temperature", {"entity_id": ENT, "hvac_mode": "heat_cool",
                                        "target_temp_low": low, "target_temp_high": high})
    watch(180, 10)
    log(f"RESULT {name}: final {state()} (wanted heat_cool {low}/{high})")


log(f"start: {state()}")
call("automation", "turn_off", {"entity_id": GUARD})
try:
    trial("T1 gap0", 0, 62, 78)
    trial("T2 gap0", 0, 63, 77)
    trial("T3 gap15", 15, 64, 76)
    trial("T4 gap35", 35, 61, 79)
    combined("T5 combined", 62, 77)
finally:
    log("restore: one call heat_cool 60/80")
    call("climate", "set_temperature", {"entity_id": ENT, "hvac_mode": "heat_cool",
                                        "target_temp_low": 60, "target_temp_high": 80})
    watch(180, 15)
    call("automation", "turn_on", {"entity_id": GUARD})
    log(f"end: {state()}; guard {requests.get(f'{URL}/api/states/{GUARD}', headers=H, timeout=30).json()['state']}")
