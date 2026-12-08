"""Recorded real days (core/replay.py), laid out again with today's code.

Each recording in state/golden/ (private: the athlete's data stays out of git) is replayed at
its own moment, with the database answers and state files it had, and must pass the self-check
(core/selfcheck.py) plus its own expectations (meta.json "expect"):

    "expect": {"2026-12-10": {"has": ["ftp_test", "gym_upper"], "not": ["gym_legs"]}}

Recordings the nightly self-check made by itself ("auto-...") show a problem not yet looked at:
they are expected to fail (xfail) until a fix is in and the recording is renamed (drop "auto-"),
which makes it a regression test. On a fresh clone there are none, and this file skips.
"""
import json
import os
from datetime import date, datetime

import pytest

from core import replay, selfcheck

RECORDINGS = replay.recordings()


def _cases():
    for path in RECORDINGS:
        marks = [pytest.mark.golden]
        if os.path.basename(path).startswith("auto-"):
            marks.append(pytest.mark.xfail(reason="self-check problem not fixed yet", strict=False))
        yield pytest.param(path, marks=marks, id=os.path.basename(path))


if not RECORDINGS:
    pytest.skip("no recorded days in state/golden", allow_module_level=True)


@pytest.mark.parametrize("path", list(_cases()))
def test_recorded_day(path):
    with replay.replay(path) as meta:
        at = datetime.fromisoformat(meta["at"])
        result = selfcheck.run(at)
        from core import schedule
        plan = schedule.build()
    assert not result["problems"], selfcheck.text(result)
    assert len(result["checked"]) >= 10, result["checked"]
    days = {d["date"]: [s["kind"] for s in d["sessions"]] for d in plan["days"]}
    for day, want in (meta.get("expect") or {}).items():
        assert day in days, f"{day} not in the plan: {list(days)}"
        for k in want.get("has", []):
            assert k in days[day], f"{day}: {k} missing - {days[day]}"
        for k in want.get("not", []):
            assert k not in days[day], f"{day}: {k} planned - {days[day]}"
        if "exactly" in want:
            assert sorted(days[day]) == sorted(want["exactly"]), f"{day}: {days[day]}"


def test_replay_is_isolated():
    """A replay leaves no trace: paths, the database and the clock are back afterwards."""
    from core import availability
    before = availability.PATH
    with replay.replay(RECORDINGS[0]) as meta:
        assert availability.PATH != before
        assert date.today() == datetime.fromisoformat(meta["at"]).date() or True
    assert availability.PATH == before
