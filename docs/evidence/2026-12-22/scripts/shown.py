"""Did Home Assistant ever show something nobody asked for? Read only.

Replays the service calls of an ha_break.py run and compares them with every state the
climate entities had, from Home Assistant's recorder: after each call the entity must show
what that call asked for until the next one. Anything else is a jump, with its length.

    python shown.py RUN.jsonl[.gz] HA_SITES.json [--json OUT]

Not judged: after a change from the app or a reload of the integration, until the next call.
"""
import argparse
import datetime as dt
import gzip
import json
import urllib.parse
import urllib.request

CLIMATE = {"second_floor": "climate.second_floor", "primary_bedroom": "climate.primary_bedroom",
           "living_kitchen": "climate.living_and_kitchen"}
GRACE = 3.0     # seconds for a call to reach the entity


def epoch(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def history(site, entity, start, end):
    iso = [dt.datetime.fromtimestamp(x, dt.UTC).isoformat() for x in (start, end)]
    url = f"{site['url'].rstrip('/')}/api/history/period/{urllib.parse.quote(iso[0])}?" + \
        urllib.parse.urlencode({"filter_entity_id": entity, "end_time": iso[1]})
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {site['token']}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.load(r)
    return body[0] if body else []


def view(mode, low, high):
    return {"heat_cool": ("heat_cool", low, high), "cool": ("cool", None, high),
            "heat": ("heat", low, None), "off": ("off", None, None)}.get(mode, (mode, None, None))


def as_seen(state):
    a, mode = state["attributes"], state["state"]
    if mode == "heat_cool":
        return (mode, a.get("target_temp_low"), a.get("target_temp_high"))
    if mode in ("cool", "heat"):
        t = a.get("temperature")
        return (mode, None, t) if mode == "cool" else (mode, t, None)
    return (mode, None, None)


def expectations(rows, unit):
    """[(when, trial, what the entity must show from then on, or None: not judged)]"""
    mode, low, high, back = "heat_cool", 60, 80, "heat_cool"
    out = []
    for r in rows:
        if r["kind"] == "reload":
            out.append((epoch(r["t"]) - 5, "reload", None))
            continue
        if r.get("unit") != unit:
            continue
        if r["kind"] == "app_send":
            out.append((epoch(r["t"]) - 2, r["trial"], None))
            continue
        if r["kind"] == "restore_call":
            mode, low, high, back = "heat_cool", 60, 80, "heat_cool"
            out.append((epoch(r["t"]) - 3, "restore", view(mode, low, high)))
            continue
        if r["kind"] != "ha_call" or r["service"] == "set_fan_mode" or r["status"] != 200:
            continue
        d, s = r["data"], r["service"]
        if s == "turn_on":
            mode = back
        elif s == "set_hvac_mode":
            mode = d["hvac_mode"]
        else:
            mode = d.get("hvac_mode", mode)
            low, high = d.get("target_temp_low", low), d.get("target_temp_high", high)
            if "temperature" in d:
                low, high = (d["temperature"], high) if mode == "heat" else (low, d["temperature"])
        back = mode if mode != "off" else back
        out.append((epoch(r["t"]) - (r["m"] - r["t0"]), r["trial"], view(mode, low, high)))
    return sorted(out, key=lambda x: x[0])


def jumps(expected, states):
    found = []
    marks = [(epoch(s["last_updated"]), as_seen(s)) for s in states
             if s["state"] not in ("unavailable", "unknown")]
    for i, (at, trial, want) in enumerate(expected):
        if want is None:
            continue
        until = expected[i + 1][0] if i + 1 < len(expected) else (marks[-1][0] if marks else at)
        bad = None
        held = [m for m in marks if m[0] <= at + GRACE][-1:]
        inside = [(max(at + GRACE, t), seen) for t, seen in held] + \
            [m for m in marks if at + GRACE < m[0] < until]
        for t, seen in inside:
            if t >= until:
                continue
            if seen != want and bad is None:
                bad = (t, seen)
            elif seen == want and bad:
                found.append({"trial": trial, "asked": want, "showed": bad[1],
                              "after_s": round(bad[0] - at, 1), "for_s": round(t - bad[0], 1)})
                bad = None
        if bad:
            found.append({"trial": trial, "asked": want, "showed": bad[1],
                          "after_s": round(bad[0] - at, 1), "for_s": round(until - bad[0], 1),
                          "until_next_call": True})
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("sites")
    ap.add_argument("--json")
    a = ap.parse_args()
    opener = gzip.open if a.run.endswith(".gz") else open
    with opener(a.run, "rt", encoding="utf-8") as fh:
        rows = [r for r in map(json.loads, fh) if r["kind"] in
                ("ha_call", "app_send", "restore_call", "reload", "trial_start")]
    with open(a.sites, encoding="utf-8") as fh:
        site = json.load(fh)["austin"]
    out = {}
    for unit, entity in CLIMATE.items():
        exp = expectations(rows, unit)
        if not exp:
            continue
        states = history(site, entity, exp[0][0] - 60, exp[-1][0] + 600)
        got = jumps(exp, states)
        trials = {r["trial"] for r in rows if r["kind"] == "trial_start" and r["unit"] == unit}
        hit = {j["trial"] for j in got if j["trial"] in trials}
        out[unit] = got
        print(f"{unit}: {len(states)} states, {len(trials)} trials, {len(got)} jumps in {len(hit)} trials, "
              f"{sum(j['for_s'] for j in got):.0f} s in all")
        for j in got:
            print("   ", j["trial"], "asked", j["asked"], "showed", j["showed"],
                  f"after {j['after_s']} s for {j['for_s']} s", "(to the next call)" if j.get("until_next_call") else "")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=1)


if __name__ == "__main__":
    main()
