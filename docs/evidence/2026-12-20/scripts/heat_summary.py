"""Summarize a kumo_heat.py run: per trial, the sends, every distinct report (from reads
and pushes), which carried a spHeat from before the last command, and the verdict."""
import datetime, json, sys
rows = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8")]
trials = {}
order = []
for r in rows:
    t = r["trial"]
    if t not in trials:
        trials[t] = {"sends": [], "reports": {}, "check": None, "verdicts": []}
        order.append(t)
    d = trials[t]
    ts = datetime.datetime.fromisoformat(r["t"])
    if r["kind"] == "send":
        d["sends"].append((ts, r["commands"]))
    if r["kind"] in ("push", "read", "report_read", "quiet_report", "quiet_end"):
        rv = (r.get("payload") or {}).get("realValues", "MISSING") if r["kind"] == "push" else r.get("rv", "MISSING")
        if rv != "MISSING":
            d.setdefault("rv", []).append((ts, rv, r["kind"]))
    if r["kind"] == "quiet_report":
        d.setdefault("quiet", []).append(f"{r['why']} +{r['at']}s {r['mode']} {r['spHeat']} [{r['cls']}] rv={r['rv']}")
    if r["kind"] in ("push", "report_read"):
        p = r.get("payload") or r
        u = p.get("updatedAt") or (r.get("upd") and "x" + r["upd"])
        if r["kind"] == "push":
            u = (p.get("updatedAt") or "")[11:23]
            val, mode, src = p.get("spHeat"), p.get("operationMode"), "push"
        else:
            u, val, mode, src = r["upd"], r["spHeat"], r["mode"], "read"
        if u and u not in d["reports"]:
            d["reports"][u] = (ts, mode, val, src)
    elif r["kind"] == "check":
        d["check"] = r
    elif r["kind"] == "verdict":
        d["verdicts"].append(r["result"])
for t in order:
    d = trials[t]
    if not d["sends"]:
        continue
    last_ts, last_cmd = d["sends"][-1]
    first_ts = d["sends"][0][0]
    target = last_cmd.get("spHeat")
    sent_before = {c.get("spHeat") for _, c in d["sends"][:-1]}
    out = []
    for u, (ts, mode, val, src) in sorted(d["reports"].items(), key=lambda x: x[1][0]):
        if ts < first_ts:
            continue
        el = (ts - last_ts).total_seconds()
        tag = "ok" if (val == target and mode == "heat") else "OLD" if val != target else mode
        out.append(f"{el:+.1f}s {mode} {val} [{tag},{src}]")
    c = d["check"] or {}
    print(f"{t}: sends={[c2 for _, c2 in d['sends']]} reports={len(out)}")
    for o in out:
        print("   ", o)
    rvs = [(ts, rv) for ts, rv, _ in d.get("rv", []) if ts >= last_ts]
    nonempty = [ts for ts, rv in rvs if rv]
    cleared = [ts for ts, rv in rvs if not rv and (not nonempty or ts > nonempty[0])]
    if rvs:
        last_ne = f"{(nonempty[-1] - last_ts).total_seconds():+.1f}s" if nonempty else "never seen"
        first_clear = f"{(cleared[0] - last_ts).total_seconds():+.1f}s" if cleared else "never"
        print(f"    realValues after last send: last non-empty {last_ne}, first empty {first_clear} ({len(rvs)} observations)")
    for q in d.get("quiet", []):
        print("    quiet:", q)
    if c:
        print("    check:", {k: c.get(k) for k in ("target", "last_read", "fresh", "stale_at", "stale_last", "fresh_ok")}, d["verdicts"])
