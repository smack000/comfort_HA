"""Copy the 2026-12-20 test logs and scripts into the repo, with ids removed.

Serials become unit names; the Kumo user id, record/device UUIDs, HA config-entry and
device ids, e-mail addresses and IPs are replaced. Re-run after a test finishes.
"""
import gzip
import pathlib
import re
import shutil

SRC = pathlib.Path(__file__).parent
DST = pathlib.Path("J:/dev/comfort_HA/docs/evidence/2026-12-20")
# The real serials and user id are left out of this copy; fill them in to re-run it.
UNITS = {"<serial-073F>": "SECOND_FLOOR", "<serial-091F>": "LIVING_KITCHEN",
         "<serial-085F>": "PRIMARY_BEDROOM"}
SUBS = [
    (re.compile(r"\b<kumo-user-id>\b"), "<kumo-user-id>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b01K[0-9A-Z]{23}\b"), "<ha-entry-id>"),
    (re.compile(r"\b[0-9a-f]{32}\b"), "<ha-device-id>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<email>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<ip>"),
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), "<jwt>"),
    (re.compile(r"Bearer [\w.-]+"), "Bearer <token>"),
    # The indoor unit's own serial (the record's "serialNumber" field).
    (re.compile(r"""(["']serialNumber["']: ["'])[^"']+"""), r"\1INDOOR_SN"),
]


def clean(text: str) -> str:
    for serial, name in UNITS.items():
        text = text.replace(serial, name)
    for pattern, repl in SUBS:
        text = pattern.sub(repl, text)
    return text


def copy(name: str, out: str | None = None, only: str | None = None, gz: bool = False):
    src = SRC / name
    if not src.exists():
        print("missing", name)
        return
    text = src.read_text(encoding="utf-8", errors="replace")
    if only:
        text = "".join(line for line in text.splitlines(True) if only in line)
    text = clean(text)
    target = DST / (out or name)
    target.parent.mkdir(parents=True, exist_ok=True)
    if gz:
        with gzip.open(str(target) + ".gz", "wt", encoding="utf-8", compresslevel=9) as f:
            f.write(text)
    else:
        target.write_text(text, encoding="utf-8", newline="\n")
    print("wrote", target.name + (".gz" if gz else ""), len(text))


for stem in ("repro", "probe", "smoke", "kp", "app", "brk1", "brk"):
    for ext in ("log", "jsonl"):
        copy(f"{stem}.{ext}", f"logs/{stem}.{ext}")
copy("austin_test.log", "logs/ha-core-kumo-2026-12-20-1300-1327.log", only="kumo_cloud", gz=True)
copy("austin_core.log", "logs/ha-core-kumo-2026-12-08-to-20.log", only="kumo_cloud", gz=True)
for script in ("repro.py", "probe.py", "kumo_probe.py", "kumo_break.py", "lag.py",
               "extract_creds.py"):
    copy(script, f"scripts/{script}")
