"""Tomorrow's workouts on Intervals.icu the evening before (core/evening.py), and its self-check rules."""
import json
from datetime import date, datetime, timedelta

import pytest

from core import evening, schedule, selfcheck, today as T, workouts

NOW = datetime(2026, 12, 8, 21, 5, tzinfo=schedule.TZ)
TOMORROW = date(2026, 12, 9)


def _w(kind, status="draft", changed=False, mins=40):
    return {"kind": kind, "name": f"{kind.title()} (AI coach)", "status": status, "changed": changed,
            "in_plan": True, "moving_time_sec": mins * 60, "sport": "run"}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    calls = {"pushed": [], "locked": 0}
    lock = {"date": TOMORROW.isoformat(), "sessions": [{"kind": "run"}], "status": "available"}
    day = {"date": TOMORROW.isoformat(), "workouts": [_w("run")]}

    def decide_evening(d):
        calls["locked"] += 1
        return lock

    def push(d, kind, now=False):
        assert now and d == TOMORROW.isoformat()
        calls["pushed"].append(kind)
        return {**next(w for w in day["workouts"] if w["kind"] == kind), "status": "pushed"}
    monkeypatch.setattr(T, "decide_evening", decide_evening)
    monkeypatch.setattr(workouts, "for_day", lambda d: day)
    monkeypatch.setattr(workouts, "push", push)
    monkeypatch.setattr(evening, "SELFCHECK_LAST", str(tmp_path / "last.json"))
    monkeypatch.setattr(evening, "_weather", lambda day: None)
    return calls, lock, day, tmp_path


def test_locks_and_pushes_tomorrow(setup):
    calls, lock, day, _ = setup
    out = evening.run(NOW)
    assert calls == {"pushed": ["run"], "locked": 1}
    assert out["sent"] == ["Run · 40 min"] and "Tomorrow, Wed 09.12. - on Intervals.icu now" in out["text"]
    assert "amber asks you first" in out["text"]


def test_skipped_stays_skipped_and_pushed_isnt_resent(setup):
    calls, lock, day, _ = setup
    day["workouts"] = [_w("run", "skipped"), _w("gym_upper", "pushed")]
    out = evening.run(NOW)
    assert calls["pushed"] == [] and out["sent"] == ["Gym_Upper · 40 min"]


def test_a_failed_push_says_so(setup, monkeypatch):
    calls, lock, day, _ = setup

    def boom(*a, **k):
        raise RuntimeError("503")
    monkeypatch.setattr(workouts, "push", boom)
    out = evening.run(NOW)
    assert out["failed"] and "Not sent: Run (503)" in out["text"]


def test_held_back_on_a_problem_with_tomorrow(setup):
    calls, lock, day, tmp = setup
    last = {"at": NOW.isoformat(), "problems": [{"check": "pin not honoured", "day": TOMORROW.isoformat(), "text": "x"}]}
    (tmp / "last.json").write_text(json.dumps(last))
    out = evening.run(NOW)
    assert out["held"] and calls == {"pushed": [], "locked": 0} and "held back" in out["text"]
    last["problems"] = [{"check": "next session differs from the plan", "day": None, "text": "x"},
                        {"check": "pin misread", "day": "2026-12-12", "text": "x"}]
    (tmp / "last.json").write_text(json.dumps(last))
    assert not evening.run(NOW)["held"], "problems elsewhere don't hold tomorrow back"
    last["at"] = (NOW - timedelta(days=1)).isoformat()
    last["problems"] = [{"check": "plan builds", "day": None, "text": "boom"}]
    (tmp / "last.json").write_text(json.dumps(last))
    assert not evening.run(NOW)["held"], "yesterday's self-check doesn't count"


def test_not_after_midnight(setup):
    calls, lock, day, _ = setup
    out = evening.run(NOW.replace(day=9, hour=0, minute=30))
    assert calls["locked"] == 0 and out["text"] is None


def test_rest_and_days_off(setup):
    calls, lock, day, _ = setup
    lock["sessions"], day["workouts"] = [], []
    assert evening.run(NOW)["text"] == "📅 Tomorrow, Wed 09.12.: rest day."
    lock["status"] = "unavailable"
    assert evening.run(NOW)["text"] is None


# --- self-check rules ---

def test_evening_changes_notice(monkeypatch):
    locks = {date(2026, 12, 8) - timedelta(days=i): {"date": "x", "evening": {"at": "x"}, "version": 2,
                                                       "history": [{}, {"reason": "red"}]} for i in range(3)}
    monkeypatch.setattr(T, "load", lambda d=None: locks.get(d))
    r = selfcheck._Report()
    selfcheck.check_evening_changes(r, date(2026, 12, 8))
    assert [n["check"] for n in r.notices] == ["evening plan changed often"]
    locks.popitem()
    r = selfcheck._Report()
    selfcheck.check_evening_changes(r, date(2026, 12, 8))
    assert r.notices == []


def test_tomorrow_must_match_its_lock(monkeypatch):
    today = date(2026, 12, 8)
    lock = {"sessions": [{"kind": "run", "detail": "Easy run 40 min"}], "availability": {"status": None}}
    monkeypatch.setattr(T, "load", lambda d=None: lock if d == TOMORROW else None)
    monkeypatch.setattr(T, "_availability_key", lambda d: {"status": None})
    plan = {"days": [{"date": TOMORROW.isoformat(), "sessions": [{"kind": "run", "detail": "Easy run 40 min"}]}]}
    r = selfcheck._Report()
    selfcheck.check_tomorrow_lock(r, plan, today)
    assert r.problems == []
    plan["days"][0]["sessions"][0]["detail"] = "Long run 75 min"
    selfcheck.check_tomorrow_lock(r, plan, today)
    assert [p["check"] for p in r.problems] == ["tomorrow differs from the evening lock"]
    r = selfcheck._Report()
    monkeypatch.setattr(T, "_availability_key", lambda d: {"status": "unavailable"})
    selfcheck.check_tomorrow_lock(r, plan, today)
    assert r.problems == [], "availability changed: the morning re-lays it"
