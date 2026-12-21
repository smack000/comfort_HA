"""Summarise kumo_lab.py output. Reads the trial_end lines (and counts the rest).

Usage: analyze.py FILE.jsonl [FILE.jsonl ...]

Every table gives counts with their own denominator: a trial whose outcome is
unknown (no reading, no forced report) is counted as unknown, never as right or
wrong. Trials another writer touched, or that could not be completed, are left
out and counted. The optional unit (living_kitchen) is never pooled. The S/D
comparison is a permutation test inside each run, unit and block (the labels S
and D are shuffled among that block's S/D trials with a known outcome); the pooled
Fisher p is given for description only.

An outcome is True, False or None. None (unknown) is in no numerator and no
denominator; it is shown as "?n" beside the fraction.

Phase hold has its own section and ends with the decision rule agreed before the
run (smart hold against a fixed 160 s hold), each criterion PASS, FAIL or NOT
REACHED. A hold trial is a loss if either setpoint was wrong at either of the two
scoring reads; a read that cannot be judged makes the trial unknown, never ok.
"""
import collections
import datetime
import json
import math
import random
import statistics
import sys

OPTIONAL = {"living_kitchen"}
EXCLUDE = {"foreign_write", "incomplete"}


def stamp(text):
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fisher(a, n1, b, n2):
    """One-sided p that b of n2 is this much below a of n1."""
    k = a + b
    if not n1 or not n2:
        return None
    return sum(math.comb(n2, x) * math.comb(n1, k - x) for x in range(b + 1)
               if 0 <= k - x <= n1) / math.comb(n1 + n2, k)


def tri(values):
    """'wrong 2 / correct 17 / unknown 1' for a list of states."""
    c = collections.Counter(values)
    return " / ".join(f"{k} {c[k]}" for k in ("wrong", "correct", "unknown") if c[k]) or "-"


def frac(trials, test):
    """'hits/known' and, if any, '?unknown'. Unknown is never counted as False."""
    got = [test(t) for t in trials]
    known = [g for g in got if g is not None]
    text = f"{sum(1 for g in known if g)}/{len(known)}"
    return text + (f" ?{len(got) - len(known)}" if len(got) != len(known) else "")


def watched(t):
    """Was there any adapter report to judge the watch by?"""
    return bool(t["reports"]) and "sources_disagree" not in t["flags"]


def bounced(t):
    return True if t["bounce"] else False if watched(t) else None


def bounced_win(t):
    return True if t["bounce_win"] else False if watched(t) else None


def never_matched(t):
    return None if not watched(t) else bool(t["never_matched"])


def ended_wrong(t):
    """Wrong on the end GET or the forced read; False only if nothing is unknown."""
    states = [t["end_get"]["state"]] + ([t["fresh"]["state"]] if t.get("fresh") else [])
    return True if "wrong" in states else False if set(states) == {"correct"} else None


def lost(t):
    """The adapter still reported the old values 60 s after the end. Wrong only on
    the record (no adapter answer) stays unknown; see persistent_by_record."""
    loss = t.get("loss")
    if loss is None:
        return ended_wrong(t)   # False when it ended right, None when unknown
    return {"persistent": True, "recovered": False, "record_stale": False}.get(loss)


def gap_cell(t):
    """Does a t4 trial belong in the gap cell it was planned for?"""
    timing = t.get("timing") or {}
    if t.get("gap") == "settled":
        return timing.get("settled_verified") is True and (timing.get("gap_got") or 0) >= 240
    got = timing.get("gap_got")
    return isinstance(got, (int, float)) and abs(got - t["gap"]) <= 1.0


# Set before the run; never shrunk. Pairs and bursts are judged apart: per workload the
# smart and fixed160 trials needed, the smart trials that must go out before +110 s
# (all, and on each unit), and the +20 s pair controls that show the night can lose.
HOLD_NEED = {"pair": {"prefix": "hold-", "smart": 32, "fixed160": 12, "early": 20, "unit": 8},
             "burst": {"prefix": "burst-", "smart": 16, "fixed160": 8, "early": 10, "unit": 4}}
CTL_NEED = 12


def hold_rule(trials, kind="pair"):
    """The decision rule for one workload of phase hold. Returns (rows, verdict); a
    row is (criterion, PASS / FAIL / NOT REACHED, the counts behind it). In a burst
    the gap is from the first send to the last one."""
    need = HOLD_NEED[kind]
    arm = lambda name: [t for t in trials if t["arm"] == need["prefix"] + name]  # noqa: E731
    n_of = lambda g, what: sum(1 for t in g if t["outcome"] == what)       # noqa: E731
    timed = lambda g: [t for t in g if t["hold"]["on_time"]]              # noqa: E731
    gap = lambda t: t["hold"]["gap_got"]                                   # noqa: E731
    smart, fixed, flat = arm("smart"), timed(arm("fixed160")), timed(arm("flat110"))
    ctl = timed([t for t in trials if t["arm"] == "hold-ctl20"])
    rows = []

    def row(name, verdict, text):
        rows.append((name, verdict, text))
        return verdict
    counts = lambda g: (f"{n_of(g, 'loss')} lost, {n_of(g, 'ok')} ok, "    # noqa: E731
                        f"{n_of(g, 'unknown')} unknown of {len(g)} run")
    loss = n_of(smart, "loss")
    r_smart = row(f"smart: 0 lost of {need['smart']}",
                  "FAIL" if loss else "PASS" if n_of(smart, "ok") >= need["smart"]
                  else "NOT REACHED", counts(smart))
    by = collections.defaultdict(list)
    for t in smart:
        by[t["hold"]["release"]].append(t)
    det = by.get("detector", [])
    row("smart: 0 lost of the detector releases", "FAIL" if n_of(det, "loss") else
        "PASS" if det and not n_of(det, "unknown") else "NOT REACHED",
        "; ".join(f"{k}: {counts(by[k])}" for k in ("detector", "cap110", "cap120") if k in by) or "none run")
    r_fixed = row(f"fixed160: 0 lost of {need['fixed160']}",
                  "FAIL" if n_of(fixed, "loss") else "PASS" if n_of(fixed, "ok") >= need["fixed160"]
                  else "NOT REACHED", counts(fixed) + f"; off the clock by over 2 s: "
                  f"{len(arm('fixed160')) - len(fixed)}")
    r_ctl = row(f"ctl20 (pairs at +20 s): at least 2 lost of {CTL_NEED}",
                "PASS" if n_of(ctl, "loss") >= 2 else
                "FAIL" if n_of(ctl, "loss") + n_of(ctl, "ok") >= CTL_NEED else "NOT REACHED",
                counts(ctl))
    same = [t for t in flat if t["outcome"] == "loss" and t["hold"]["shadow"].get("reason") == "cap110"]
    r_flat = row("flat110: no loss where the smart rule would also have sent at +110 s",
                 "FAIL" if same else "PASS" if flat else "NOT REACHED",
                 counts(flat) + f"; lost on the same timeout path: {len(same)}")
    units = sorted({t["unit"] for t in smart})
    early = [t for t in smart if gap(t) < 110]
    per = {u: sum(1 for t in early if t["unit"] == u) for u in units}
    met = len(early) >= need["early"] and len(units) >= 2 and all(v >= need["unit"] for v in per.values())
    r_early = row(f"smart: at least {need['early']} of {need['smart']} sent before +110 s, at least "
                  f"{need['unit']} of {need['smart'] // 2} on each unit",
                  "PASS" if met else "FAIL" if len(smart) >= need["smart"] else "NOT REACHED",
                  f"{len(early)} of {len(smart)}; per unit {per}")

    def saved(ref):
        base = {u: [gap(t) for t in ref if t["unit"] == u] for u in units}
        return [statistics.mean(base[t["unit"]]) - gap(t) for t in smart if base[t["unit"]]]
    s160, s110 = saved(fixed), saved(flat)
    full = len(s160) == len(smart) and len(smart) >= need["smart"]
    r_s160 = row("smart: saves a median of 70 s and a mean of 65 s against fixed160 (same unit)",
                 "NOT REACHED" if not s160 or not full else
                 "PASS" if statistics.median(s160) >= 70 and statistics.mean(s160) >= 65 else "FAIL",
                 f"median {statistics.median(s160):.1f} s, mean {statistics.mean(s160):.1f} s over "
                 f"{len(s160)} trials" if s160 else "no fixed160 trial on the same unit")
    full = len(s110) == len(smart) and len(smart) >= need["smart"]
    r_s110 = row("smart: saves a mean of 15 s against flat110 (same unit)",
                 "NOT REACHED" if not s110 or not full else
                 "PASS" if statistics.mean(s110) >= 15 else "FAIL",
                 f"mean {statistics.mean(s110):.1f} s over {len(s110)} trials" if s110
                 else "no flat110 trial on the same unit")
    safe, speed = (r_smart, r_fixed, r_ctl, r_flat), (r_early, r_s160, r_s110)
    what = ("commands that set both setpoints" if kind == "pair"
            else "bursts of one-key spCool commands, with the taps still waiting merged")
    if loss and r_fixed == "PASS":
        verdict = "KEEP 160 s: the smart hold lost a command and the fixed hold lost none"
    elif r_fixed == "FAIL":
        verdict = "INCONCLUSIVE: the fixed 160 s hold lost a command too"
    elif "NOT REACHED" in safe + speed or r_ctl == "FAIL":
        verdict = ("INCONCLUSIVE: a required count was not reached, or the +20 s control did not "
                   "lose often enough to show the night could lose commands")
    elif "FAIL" in safe:
        verdict = "KEEP 160 s: a reliability criterion failed"
    elif "FAIL" in speed:
        verdict = "NO SWITCH: nothing lost, but the smart hold did not save enough time"
    else:
        verdict = (f"ACCEPT the smart hold for a monitored rollout on these units, for {what}; "
                   "keep the 180 s settle check")
    return rows, verdict


def hold_report(ends, rows):
    trials = [t for t in ends if t["arm"].startswith(("hold-", "burst-")) and t.get("hold")]
    rets = [t for t in ends if t.get("ret")]
    if not trials and not rets:
        return
    print("\n== phase hold: pair and burst trials (loss = any wrong value at the +180 s or +200 s "
          "read; in a burst the gap is first send to last send) ==")
    cell = collections.defaultdict(list)
    for t in trials:
        cell[t["unit"], t["arm"].replace("hold-", "pair ").replace("burst-", "burst ")].append(t)
    for (unit, name), g in sorted(cell.items()):
        c = collections.Counter(t["outcome"] for t in g)
        way = collections.Counter((t["direction"], t["outcome"]) for t in g)
        gaps = sorted(t["hold"]["gap_got"] for t in g)
        print(f"{unit} {name}: run {len(g)} | lost {c['loss']}, ok {c['ok']}, unknown {c['unknown']}"
              f" | fwd lost {way['fwd', 'loss']} of {sum(v for (d, _), v in way.items() if d == 'fwd')},"
              f" rev lost {way['rev', 'loss']} of {sum(v for (d, _), v in way.items() if d == 'rev')}"
              f" | X to Y: min {gaps[0]:.1f}, median {statistics.median(gaps):.1f}, mean "
              f"{statistics.mean(gaps):.1f}, max {gaps[-1]:.1f} s | off the clock "
              f"{sum(1 for t in g if not t['hold']['on_time'])} | lost at both reads "
              f"{sum(1 for t in g if t.get('persistent'))}")
    skips = collections.Counter((r["unit"], r.get("arm"), r.get("reason")) for r in rows
                                if r["kind"] == "trial_skip" and str(r.get("arm")).startswith(("hold-", "burst-", "ret")))
    for key, n in sorted(skips.items(), key=str):
        print(f"  not run {n}: {key}")
    print("\nsmart: why Y went out (actual), and what the same rule would have done in the other arms (shadow)")
    why = collections.Counter((t["arm"], t["unit"], t["hold"]["release"], t["outcome"])
                              for t in trials if t["arm"].endswith("-smart"))
    for key, n in sorted(why.items()):
        print(f"  {key}: {n}")
    for name in sorted({t["arm"] for t in trials if not t["arm"].endswith("-smart")}):
        g = [t for t in trials if t["arm"] == name]
        sh = collections.Counter((t["hold"]["shadow"].get("reason"), t["outcome"]) for t in g)
        at = [t["hold"]["shadow"]["at"] for t in g if t["hold"]["shadow"].get("reason") == "detector"]
        print(f"  {name} shadow (reason, outcome): {dict(sh)}"
              + (f"; detector would have fired at median {statistics.median(at):.1f} s" if at else ""))
    events = collections.Counter(e["event"] for t in trials for e in t["hold"]["events"])
    print("  detector events:", dict(events), "| polls", sum(t["hold"]["polls"] for t in trials),
          "failed", sum(t["hold"]["failed_polls"] for t in trials))
    for t in trials:
        if t["arm"] == "hold-pilot":
            print(f"  pilot {t['unit']} {t['direction']}: resend {t['hold']['resend']}, outcome "
                  f"{t['outcome']} (scored after its last send; not part of the rule)")
    bursts = [t for t in trials if t["arm"].startswith("burst-")]
    if bursts:
        print("\nbursts: sends and merged taps per trial (arm: sends/merged -> trials)")
        tally = collections.Counter((t["arm"], t["hold"]["sends"], t["hold"]["merged"]) for t in bursts)
        for (name, sends, merged), n in sorted(tally.items()):
            print(f"  {name}: {sends} sent, {merged} merged -> {n}")
    asked = ({18, 17, 15.5}, {24, 25, 26.5})   # the pair trials' heat and cool values

    def source(t, e):
        if e.get("back") is None and t["arm"].startswith("hold-") and all(
                value in values for value, values in zip(e.get("sp") or (None, None), asked)):
            return "mixed"
        return e.get("back")
    deep = collections.Counter(
        (t["arm"], "during a hold" if "event" in e else "after the last send", source(t, e))
        for t in trials for e in [e for e in t["hold"]["events"] if e["event"] == "off_target"]
        + t.get("reverts", []))
    print("\nreverts seen (arm, when, commands back; 1 = the command before the newest, mixed = "
          "heat from one command and cool from another, None = neither):")
    for key, n in sorted(deep.items(), key=str):
        print(f"  {key}: {n}")
    print("\nevery trial: unit, trial, first send UTC, gap, release, shadow, outcome, the two reads "
          "(state, pair, commands back), taps of a burst as cool@asked>sent")
    for t in trials:
        h = t["hold"]
        taps = " taps " + " ".join(
            f"{r['cool']}@{r['requested']}>" + (str(r["sent"]) if r["sent"] is not None
                                                 else f"merged into {r['merged_into']}")
            for r in h["taps"]) if h.get("taps") else ""
        print(f"  {t['unit']} {t['trial']}: X {h['x_utc']} gap {h['gap_got']} {h['release']} "
              f"shadow {h['shadow'].get('reason')}@{h['shadow'].get('at')} -> {t['outcome']} "
              + " ".join(f"[+{e['after']} {e['state']} {e['sp']} back {e.get('back')} {e['why'] or ''}]"
                         for e in t["ends"]) + taps)
    if rets:
        print("\n== phase hold: mode returns (cool 17/25, then one auto 15.5/26.5; not part of the rule) ==")
        cell = collections.defaultdict(list)
        for t in rets:
            cell[t["unit"], t["ret"]["dwell"]].append(t)
        for (unit, dwell), g in sorted(cell.items()):
            c = collections.Counter(t["outcome"] for t in g)
            print(f"{unit} after {dwell} s in cool: run {len(g)} | lost {c['loss']}, ok {c['ok']}, "
                  f"unknown {c['unknown']} | cool was reported before the return in "
                  f"{sum(1 for t in g if t['ret']['cool_reported'])} | wrong reads ended on "
                  f"{dict(collections.Counter(str(e['sp']) for t in g for e in t['ends'] if e['state'] == 'wrong'))}")
    for kind, title in (("pair", "pairs: X, then Y, both setpoints"),
                        ("burst", "bursts: four one-key spCool taps")):
        if not trials:
            break
        print(f"\n== phase hold: the decision rule for {title} (smart hold against a fixed 160 s hold) ==")
        table, verdict = hold_rule(trials, kind)
        for name, result, text in table:
            print(f"  {result:<11} {name} -- {text}")
        print("  VERDICT:", verdict)
    if trials:
        print("  Each workload stands alone: a pass for pairs says nothing about bursts, and the "
              "reverse. burst-replay (all four taps sent, no hold) is reported above, not judged.")
        print("  (one run, two units, two-setpoint commands in autoHeat or autoCool as logged; "
              "0 lost of 32 still leaves a 95 % upper bound of about 9 %, 0 of 16 about 17 %)")


def permutation(trials, outcome, rounds=20000):
    """D minus S, and the one-sided p that D is this much lower, shuffling the arm
    labels inside each run, unit and block. Unknown outcomes are left out."""
    strata = collections.defaultdict(list)
    for t in trials:
        y = outcome(t)
        if y is not None:
            strata[(t.get("run"), t["unit"], t.get("block"))].append((t["arm"], bool(y)))
    strata = [s for s in strata.values() if {a for a, _ in s} == {"S", "D"}]
    if not strata:
        return None

    def diff(groups):
        d = [y for g in groups for a, y in g if a == "D"]
        s = [y for g in groups for a, y in g if a == "S"]
        return sum(d) / len(d) - sum(s) / len(s)
    seen, rng, low = diff(strata), random.Random(1), 0
    for _ in range(rounds):
        shuffled = []
        for group in strata:
            arms = [a for a, _ in group]
            rng.shuffle(arms)
            shuffled.append(list(zip(arms, [y for _, y in group], strict=True)))
        low += diff(shuffled) <= seen + 1e-12
    return seen, low / rounds, len(strata)


def main():
    rows, runs, bad = [], {}, collections.Counter()
    for path in sys.argv[1:]:
        lines = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    bad[path] += 1   # a truncated line: counted, the rest still read
        ids = {r.get("run") for r in lines}
        if ids & set(runs):
            print(f"SKIPPED {path}: run {sorted(ids & set(runs))} was already read")
            continue
        for run in ids:
            runs[run] = path
        rows += lines
    print(f"{len(rows)} lines from {len(runs)} run(s); malformed lines: {dict(bad) or 0}")
    kinds = collections.Counter((r.get("unit"), r["kind"]) for r in rows)
    for r in rows:
        if r["kind"] in ("start", "abort", "end", "unit_dropped", "out_of_time", "eligible"):
            print("  ", {k: v for k, v in r.items() if k not in ("t", "m", "trial")})

    print("\n== coverage, per unit ==")
    for unit in sorted({u for u, _ in kinds if u != "-"}):
        failed = sum(1 for r in rows if r["kind"] == "get" and r["unit"] == unit
                     and r.get("status") != 200)
        print(f"{unit}: GET {kinds[unit, 'get']} (failed {failed}), push {kinds[unit, 'push']}, "
              f"HA samples {kinds[unit, 'ha_diag']}, sends {kinds[unit, 'send']}, refused "
              f"{kinds[unit, 'send_refused']}, 429 {kinds[unit, 'rate_limited']}, other writers "
              f"{kinds[unit, 'foreign_write']}, trials {kinds[unit, 'trial_end']}, skipped "
              f"{kinds[unit, 'trial_skip']}")
    print("socket: connects", sum(v for (_, k), v in kinds.items() if k == "socket_connected"),
          "drops", kinds["-", "socket_down"], "silent", kinds["-", "socket_silent"],
          "logins", kinds["-", "login_ok"], "401 retries", kinds["-", "http_retry"])
    skips = collections.Counter((r["unit"], r.get("arm"), r.get("reason")) for r in rows
                                if r["kind"] == "trial_skip")
    for key, n in sorted(skips.items(), key=str):
        print(f"  skipped {n}: {key}")

    ends = [r for r in rows if r["kind"] == "trial_end"]
    flagged = [t for t in ends if EXCLUDE & set(t["flags"])]
    clean = [t for t in ends if not EXCLUDE & set(t["flags"])]
    print(f"\ntrials: {len(ends)}; left out (another writer, or incomplete): {len(flagged)}",
          dict(collections.Counter((t["unit"], t["arm"]) for t in flagged)))
    print("other flags (kept):", dict(collections.Counter(f for t in clean for f in t["flags"])))
    print("forced reads:", dict(collections.Counter(
        (t.get("fresh") or {}).get("how") for t in ends if t.get("fresh"))))

    def table(title, trials, key):
        print(f"\n== {title} ==")
        groups = collections.defaultdict(list)
        for t in trials:
            groups[key(t)].append(t)
        for name in sorted(groups, key=str):
            g = groups[name]
            print(f"{name}: n {len(g)} | never matched {frac(g, never_matched)}"
                  f" | bounce {frac(g, bounced)}, in window "
                  f"{frac(g, bounced_win)} | last report {tri(t['last_report'] for t in g)}"
                  f" | end GET {tri(t['end_get']['state'] for t in g)}"
                  f" | forced {tri((t.get('fresh') or {}).get('state', 'unknown') for t in g)}"
                  f" | persistent loss {frac(g, lost)}, by the record only "
                  f"{sum(1 for t in g if t.get('loss') in ('persistent_by_record', 'record_stale'))}"
                  f" | other field changed {frac(g, lambda t: t['untouched'])}"
                  f" | stage flip {frac(g, lambda t: t['stage_flip'])}")
        return groups

    ab = [t for t in clean if t["arm"] in ("S", "D", "A", "I")]
    table("ab by unit and arm", ab, lambda t: (t["unit"], t["arm"]))
    table("ab by unit, block and arm", ab, lambda t: (t["unit"], t.get("block"), t["arm"]))
    table("ab by stage and arm", ab, lambda t: (t.get("stage"), t["arm"]))
    main_ab = [t for t in ab if t["unit"] not in OPTIONAL]
    print("\n== S against D (main units; +10 to +160 s from the first POST) ==")
    for label, outcome in (("bounce in the window", bounced_win),
                           ("ended wrong (end GET or forced read)", ended_wrong),
                           ("persistent loss (the adapter reports it wrong 60 s later)", lost)):
        s = [t for t in main_ab if t["arm"] == "S"]
        d = [t for t in main_ab if t["arm"] == "D"]
        line = f"{label}: S {frac(s, outcome)}, D {frac(d, outcome)}"
        res = permutation([t for t in main_ab if t["arm"] in ("S", "D")], outcome)
        if res:
            line += (f"; D - S = {res[0]:+.3f} over {res[2]} run-unit-blocks, permutation p "
                     f"(D lower) = {res[1]:.4f}")
        ks, kd = ([bool(y) for y in map(outcome, g) if y is not None] for g in (s, d))
        p = fisher(sum(ks), len(ks), sum(kd), len(kd))
        print(line + (f"; pooled Fisher p = {p:.4f} (descriptive)" if p is not None else ""))

    every_t4 = [t for t in clean if t["arm"] == "t4"]
    t4 = [t for t in every_t4 if gap_cell(t)]
    timed = [t for t in t4 if (t.get("timing") or {}).get("phase_ok")]
    print(f"\nt4: {len(every_t4)} trials; {len(every_t4) - len(t4)} left out of every cell (the "
          f"gap sent was over 1 s off the plan, or the settled 17/25 was not verified); phase "
          f"on target (within 3 s) in {len(timed)}; the rest count for the gap only")
    table("t4 by gap (gap as planned)", t4, lambda t: (t["unit"], t.get("gap")))
    table("t4 by phase (phase on target only)", timed, lambda t: (t["unit"], t.get("phase")))
    table("t4 by gap and phase (phase on target only, units pooled)",
          [t for t in timed if t["unit"] not in OPTIONAL], lambda t: (t.get("gap"), t.get("phase")))
    table("t4 resets", [t for t in clean if t["arm"] == "t4-reset"], lambda t: t["unit"])
    table("Home Assistant sends, lab socket off / on", [t for t in clean if t["arm"].startswith("ha-")],
          lambda t: (t["unit"], t["arm"]))
    modes = [t for t in clean if "-only-" in t["arm"] or t["arm"].endswith("-return")
             or t["arm"].startswith("mode-")]
    table("mode controls", modes, lambda t: (t["unit"], t["arm"]))
    for t in modes:
        if t["arm"].endswith("-return"):
            print(f"  {t['unit']} {t['arm']}: a setpoint of the old auto pair (17.5 or 24.5) seen at "
                  f"{t['marker_rows'] or 'never'}; reports {[r['sp'] for r in t['reports']][:12]}")
    for t in ends:
        if t["arm"] in ("app", "probe"):
            print(f"\n{t['unit']} {t['arm']}: first match {t['first_match']}, bounces "
                  f"{[(b['rel'], b['sp']) for b in t['bounces']]}, end GET {t['end_get']}, "
                  f"forced {t.get('fresh')}")

    hold_report(ends, rows)

    print("\n== when the losses and bounces came (trial order, session age) ==")
    for t in clean:
        if t.get("loss") or t["bounce"]:
            print(f"  {t['unit']} {t['trial']}: age {t.get('age')} s, bounce at "
                  f"{[b['rel'] for b in t['bounces']]}, loss {t.get('loss')}, realValues at the "
                  f"bounces {[b['real'] for b in t['bounces']]}")

    print("\n== realValues ==")
    c = collections.Counter()
    for r in rows:
        if r["kind"] in ("get", "push", "ha_diag") and isinstance(r.get("rec"), dict):
            real = r["rec"].get("realValues", "<absent>")
            c[r["kind"], "absent" if real == "<absent>" else "null" if real is None
              else "empty" if real == {} else "set"] += 1
    print("records by source:", {f"{k} {v}": n for (k, v), n in sorted(c.items())})
    for label, pick in (("first matching report", lambda t: [
            r for r in t["reports"] if r["rel"] == t["first_match"]][:1]),
                        ("bounce reports", lambda t: t["bounces"]),
                        ("end GET", lambda t: [t["end_get"]])):
        found = [x.get("real") for t in clean for x in pick(t)]
        print(f"{label}: {len(found)}, realValues set in "
              f"{sum(1 for x in found if x not in ({}, None, '<absent>'))}")

    late, lag = [], []
    for r in rows:
        if r["kind"] == "push" and isinstance(r.get("rec"), dict):
            upd, date, got = stamp(r["rec"].get("updatedAt")), stamp(r["rec"].get("date")), stamp(r["t"])
            if upd is not None and date is not None:
                late.append(date - upd)
                lag.append(got - date)
    if late:
        late.sort()
        lag.sort()
        print(f"\npushes: {len(late)}; emitted after updatedAt: median {late[len(late) // 2]:.1f} s, "
              f"over 5 s {sum(x > 5 for x in late)}, max {late[-1]:.1f} s; received after emit: "
              f"median {lag[len(lag) // 2]:.1f} s, max {lag[-1]:.1f} s (includes any clock offset)")


if __name__ == "__main__":
    main()
