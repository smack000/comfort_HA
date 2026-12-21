import re, sys, ast
from datetime import datetime, timezone, timedelta

path = sys.argv[1]
ts_re = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)-06:00")
sent_re = re.compile(r"Sent command to device (\w+): (\{.*?\}), Response")
poll_re = re.compile(r"Device details fetched for (\w+): (.*)$")
push_re = re.compile(r"Applied device_update (\[.*?\]) for (\w+)")
ver_re = re.compile(r"\[(v\d+)\]")

def t(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone(timedelta(hours=-6)))

events = []
for line in open(path, encoding="utf-8", errors="replace"):
    m = ts_re.match(line)
    if not m or "kumo_cloud" not in line:
        continue
    when = t(m.group(1))
    v = ver_re.search(line)
    v = v.group(1) if v else "?"
    if (s := sent_re.search(line)):
        events.append(("send", when, s.group(1), ast.literal_eval(s.group(2)), v))
    elif (p := poll_re.search(line)):
        vals = {}
        for kv in p.group(2).split(", "):
            if "=" in kv:
                k, val = kv.split("=", 1)
                vals[k] = val
        events.append(("poll", when, p.group(1), vals, v))
    elif (q := push_re.search(line)):
        events.append(("push", when, q.group(2), q.group(1), v))

def norm_mode(vals):
    mode = vals.get("operationMode")
    if vals.get("power") == "0":
        return "off"
    if mode in ("autoHeat", "autoCool"):
        return "auto"
    return mode

def shows(vals, cmd):
    for k, want in cmd.items():
        if k == "operationMode":
            if norm_mode(vals) != want:
                return False
        elif k in ("spHeat", "spCool"):
            try:
                if float(vals.get(k)) != float(want):
                    return False
            except (TypeError, ValueError):
                return False
        else:
            if str(vals.get(k)) != str(want):
                return False
    return True

def parse_upd(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None

print("sent_at(CT)          ver unit cmd | first_read_shows | adapter_ack(updatedAt>=send) via | first_push | reverted_at")
for i, (kind, when, serial, cmd, v) in enumerate(events):
    if kind != "send":
        continue
    horizon = when + timedelta(minutes=15)
    first_show = ack = first_push = revert = None
    ack_via = ""
    shown_once = False
    for kind2, w2, s2, data, _ in events[i + 1:]:
        if w2 > horizon:
            break
        if s2 != serial:
            continue
        if kind2 == "send":
            break  # next command to this unit
        if kind2 == "push" and first_push is None:
            first_push = w2
        if kind2 == "poll":
            ok = shows(data, cmd)
            upd = parse_upd(data.get("updatedAt", ""))
            if ok and first_show is None:
                first_show = w2
                shown_once = True
            if ok and ack is None and upd and upd >= when - timedelta(seconds=1):
                ack = upd
                ack_via = "read"
            if shown_once and not ok and revert is None:
                revert = w2
    def d(x, base=when):
        return "-" if x is None else f"{(x - base).total_seconds():7.1f}s"
    unit = serial[-4:]
    print(f"{when:%m-%d %H:%M:%S} {v:>4} {unit} {str(cmd)[:60]:60} | {d(first_show)} | {d(ack)} | {d(first_push)} | {d(revert)}")

print("\n--- settle: last read NOT showing the command before reads hold it (until next send to unit or 10 min)")
rows = []
for i, (kind, when, serial, cmd, v) in enumerate(events):
    if kind != "send":
        continue
    reads = []
    for kind2, w2, s2, data, _ in events[i + 1:]:
        if w2 > when + timedelta(minutes=10):
            break
        if s2 != serial:
            continue
        if kind2 == "send":
            break
        if kind2 == "poll":
            reads.append((w2, shows(data, cmd)))
    if not reads:
        continue
    shown = [w for w, ok in reads if ok]
    if not shown:
        rows.append((when, serial, cmd, None, None, "never shown"))
        continue
    first = shown[0]
    last_bad = max((w for w, ok in reads if not ok and w > first), default=None)
    held = reads[-1][1]
    rows.append((when, serial, cmd, (first - when).total_seconds(),
                 None if last_bad is None else (last_bad - when).total_seconds(),
                 "holds at end" if held else f"ENDS WRONG (last read {(reads[-1][0]-when).total_seconds():.0f}s)"))
for when, serial, cmd, first, bounce, end in rows:
    if bounce is not None or end != "holds at end":
        print(f"{when:%m-%d %H:%M:%S} {serial[-4:]} {str(cmd)[:55]:55} first={first} bounce_last_bad={bounce} {end}")
n = len(rows); b = sum(1 for r in rows if r[4] is not None)
print(f"{n} commands with reads, {b} bounced after first showing")
