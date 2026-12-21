"""The hold run's real report sequences (2026-12-21) through the coordinator.

hold_pairs.json has the 64 pair trials of
docs/evidence/2026-12-21/hold-20261221T143322Z-run.jsonl: what was held, X, Y, and the
reports between X and Y as [seconds after X, heat, cool, mode, realValues]. Y is asked
for 10 s after X, whatever the lab did.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .conftest import detail
from .test_hold import cloud, start  # noqa: F401  (cloud is a fixture)

PAIRS = json.loads((Path(__file__).parent / "hold_pairs.json").read_text())


def real_get(cloud):  # noqa: F811
    async def get(serial, *, once=False, timeout=30):
        if cloud.t:
            cloud.reads.append(round(cloud.t, 1))
        at, values = [r for r in cloud.reports if r[0] <= cloud.t][-1]
        record = detail(**{
            "updatedAt": datetime.fromtimestamp(cloud.wall + at, UTC).isoformat(),
            "realValues": {}, **values,
        })
        for sent_at, commands in cloud.posts:
            if sent_at > at:
                record.update(commands)
        return record
    return get


@pytest.mark.parametrize("trial", PAIRS, ids=[p["name"] for p in PAIRS])
async def test_real_pair(coordinator, cloud, api, monkeypatch, trial):  # noqa: F811
    monkeypatch.setattr(api, "get_device_details", real_get(cloud))
    heat, cool, mode = trial["before"]
    device = await start(coordinator, cloud, heat, cool, mode)
    await cloud.send(device, trial["x"], preserve=())
    sent = cloud.posts[0][0]
    for rel, h, c, m, real in trial["reports"]:
        cloud.report(round(sent + rel, 1), h, c, m, realValues=real)
    await cloud.run(9.6)
    call = await cloud.send(device, trial["y"], preserve=())
    assert call.done() and call.exception() is None
    gap = trial["gap"]
    await cloud.run(min(gap, 125) + 8 - 10)
    target = (trial["x"]["spHeat"], trial["x"]["spCool"])
    out = [t - sent for t, c in cloud.posts[1:]]
    if trial["arm"] == "ctl20":
        assert not out or out[0] > gap, (out, trial["reports"])
        return
    assert len(out) <= 1
    if trial["arm"] == "smart":
        ok = [r[0] for r in trial["reports"] if r[0] >= 15.5 and (r[1], r[2]) == target and not r[4]]
        low = min(ok) if ok else 110
        assert out and low <= out[0] <= gap + 6, (out, gap, trial["reports"])
        assert (trial["release"] == "detector") == (out[0] < 109.9), (out, trial["release"])
    if out:
        late = [r for r in trial["reports"] if r[0] > out[0] and (r[1], r[2]) != target]
        assert not late, (out, late)
    else:
        assert gap < 125
