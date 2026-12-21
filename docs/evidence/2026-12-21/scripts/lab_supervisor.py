"""Starts kumo_lab.py as a child process and watches it from outside.

Usage (credentials as JSON on stdin, as for kumo_lab.py; they stay in memory):

    ... | python lab_supervisor.py OUT -- run OUT --apply [kumo_lab options]

It shares no event loop, log or connection with the run. It reads two files:

* OUT.status.json, the heartbeat (every 30 s). Older than --stale seconds (600):
  the run is told to stop (SIGTERM starts its own restore), given --grace
  seconds (1500), then killed.
* OUT.intent.jsonl, the journal. The run puts a line on disk before each
  guard-off call and before each unit's first command.

The run counts as finished only on a terminal status from this very child: its
pid, phase "done", the exit code the child really returned (0 or 2), no guard
off, nothing unverified. Anything else is recovered ONCE, in two steps that do
not depend on each other:

1. `kumo_lab.py guards OUT-supervisor-guards --apply`: both automations on, read
   back. Home Assistant only; needs no cloud login.
2. `kumo_lab.py restore OUT-supervisor --apply --units ...`: heat_cool 15.5/26.5,
   verified. The units are the ones in the journal; if the journal is missing,
   unreadable or has no start line of this child, all units the run was given.

Both get the run's own --ha-sites. Nothing is recovered when the run was started
without --apply. A recovery step that runs out of time is stopped and reaped.
Exit code 0: nothing is left to do. 3: a person has to look.
"""
import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_UNITS, DEFAULT_OPTIONAL = "second_floor,primary_bedroom", "living_kitchen"


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def option(run_args, flag, default=None):
    if flag in run_args and run_args.index(flag) + 1 < len(run_args):
        return run_args[run_args.index(flag) + 1]
    return default


def finished(status, pid, returncode):
    """A terminal status of exactly this child, agreeing with its real exit code."""
    if not status or status.get("pid") != pid or status.get("phase") != "done":
        return False
    if status.get("rc") != returncode or returncode not in (0, 2):
        return False
    if status.get("guards_still_off") or status.get("not_verified"):
        return False
    units = status.get("units") or {}
    return all(u.get("restored") is True for u in units.values() if u.get("touched"))


def read_journal(path, pid):
    """What this child announced before writing. certain=False: do not trust it."""
    out = {"certain": False, "guards": [], "units": [], "failsafe": None, "ended": None,
           "lines": 0}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read().splitlines()
    except OSError:
        return out
    started, broken = False, False
    for text in raw:
        try:
            line = json.loads(text)
        except ValueError:
            broken = True
            continue
        if not isinstance(line, dict) or line.get("pid") != pid:
            continue
        out["lines"] += 1
        what = line.get("what")
        if what == "start":
            started = True
        elif what == "guard_off":
            out["guards"].append(line.get("entity"))
        elif what == "unit" and line.get("unit") not in out["units"]:
            out["units"].append(line.get("unit"))
        elif what == "failsafe":
            out["failsafe"] = {"id": line.get("id"), "fires": line.get("fires")}
        elif what == "end":
            out["ended"] = line.get("rc")
    out["certain"] = started and not broken
    return out


def write_result(path, result):
    result["t"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1)
        os.replace(path + ".tmp", path)
    except OSError as err:
        print(f"supervisor: could not write its result file ({type(err).__name__})", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", help="the same OUT the run is given")
    ap.add_argument("--stale", type=float, default=600, help="seconds without a heartbeat")
    ap.add_argument("--grace", type=float, default=1500, help="seconds for the run's own restore")
    ap.add_argument("--poll", type=float, default=30)
    ap.add_argument("--guards-timeout", type=float, default=300)
    ap.add_argument("--restore-timeout", type=float, default=3600)
    argv, run_args = sys.argv[1:], []
    if "--" in argv:   # everything after it belongs to kumo_lab.py
        argv, run_args = argv[:argv.index("--")], argv[argv.index("--") + 1:]
    args = ap.parse_args(argv)
    if len(run_args) < 2 or run_args[0] not in ("run", "app"):
        ap.error("after --: run OUT ... or app OUT ...")
    if run_args[1] != args.out:
        ap.error("the OUT after -- must be the OUT given to the supervisor")
    mode = run_args[0]
    # Recovery writes only if the run itself was allowed to write.
    authorized = "--apply" in run_args
    if mode == "app":
        scope = ["second_floor"]
    else:
        named = (option(run_args, "--units", DEFAULT_UNITS) + ","
                 + option(run_args, "--optional", DEFAULT_OPTIONAL))
        scope = list(dict.fromkeys(u for u in named.split(",") if u))
    ha_sites = option(run_args, "--ha-sites")
    creds = sys.stdin.buffer.read()
    lab = [sys.executable, os.path.join(HERE, "kumo_lab.py")]
    status_path, result_path = args.out + ".status.json", args.out + ".supervisor.json"
    result = {"action": "watching", "reason": None, "authorized": authorized, "scope": scope}
    write_result(result_path, result)

    def start(cmd, feed):
        child = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        try:
            if feed:
                child.stdin.write(creds)
            child.stdin.close()
        except OSError:
            pass
        return child

    def bounded(cmd, feed, seconds):
        """Run one recovery step. Out of time: stop it, reap it, report 'timeout'."""
        child = start(cmd, feed)
        try:
            return child.wait(seconds)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(30)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            return "timeout"

    started = time.time()
    child = start(lab + run_args, True)
    result["child_pid"] = child.pid
    write_result(result_path, result)
    reason = None
    while child.poll() is None:
        time.sleep(args.poll)
        beat = (read_json(status_path) or {}).get("beat")
        last = beat if isinstance(beat, (int, float)) and beat > started else started
        if child.poll() is None and time.time() - last > args.stale:
            reason = f"no heartbeat for {round(time.time() - last)} s"
            print(f"supervisor: {reason}; stopping the run", flush=True)
            child.terminate()   # the run restores and turns the guards on by itself
            try:
                child.wait(args.grace)
            except subprocess.TimeoutExpired:
                reason += "; the run did not stop and was killed"
                child.kill()
                child.wait()
            break
    status = read_json(status_path)
    journal = read_journal(args.out + ".intent.jsonl", child.pid)
    result.update(run_rc=child.returncode, journal=journal,
                  status_at_end={k: (status or {}).get(k) for k in (
                      "pid", "phase", "rc", "stopping", "guards_still_off", "not_verified",
                      "failsafe", "failsafe_fires")})
    if finished(status, child.pid, child.returncode):
        result.update(action="none", reason=reason or "the run finished with every unit verified")
        write_result(result_path, result)
        print("supervisor: nothing to do", flush=True)
        return 0
    reason = reason or f"the run ended (exit code {child.returncode}) without a finished status"
    if not authorized:
        result.update(action="none", reason=reason + "; it was started without --apply, so it "
                      "cannot have written and nothing is recovered")
        write_result(result_path, result)
        print("supervisor: no --apply on the run: no recovery", flush=True)
        return 0 if child.returncode == 0 else 3
    if journal["certain"] and not journal["guards"] and not journal["units"]:
        result.update(action="none", reason=reason + "; the journal shows it announced no write")
        write_result(result_path, result)
        print("supervisor: the run announced no write: no recovery", flush=True)
        return 3   # it did not do its work: someone should look
    units = journal["units"] if journal["certain"] else scope
    units = [u for u in units if u in scope] if journal["certain"] else units
    result.update(action="recover", reason=reason, units=units,
                  scope_from="journal" if journal["certain"] else "every authorized unit "
                  "(the journal is missing, unreadable or has no start line of this child)")
    write_result(result_path, result)
    print(f"supervisor: {reason}; recovering once (guards, then {units or 'no units'})",
          flush=True)
    sites = ["--ha-sites", ha_sites] if ha_sites else []
    # Step 1: the guards, on their own. No cloud login, no discovery.
    result["guards_rc"] = bounded(lab + ["guards", args.out + "-supervisor-guards", "--apply"]
                                  + sites, False, args.guards_timeout)
    write_result(result_path, result)
    # Step 2: the units. It also turns the guards on, which they already are.
    if units:
        result["restore_rc"] = bounded(
            lab + ["restore", args.out + "-supervisor", "--apply", "--units", ",".join(units),
                   "--optional", ""] + sites, True, args.restore_timeout)
    else:
        result["restore_rc"] = None
    result["guards_verified"] = result["guards_rc"] == 0
    result["units_verified"] = result["restore_rc"] == 0 if units else True
    result["verified"] = result["guards_verified"] and result["units_verified"]
    if journal["failsafe"]:
        result["note"] = ("the failsafe automation is still in Home Assistant and fires once at "
                          f"{journal['failsafe']['fires']}; delete it by hand if not wanted")
    write_result(result_path, result)
    print(f"supervisor: guards exit code {result['guards_rc']}, restore exit code "
          f"{result['restore_rc']}, verified {result['verified']}", flush=True)
    return 0 if result["verified"] else 3


if __name__ == "__main__":
    sys.exit(main())
