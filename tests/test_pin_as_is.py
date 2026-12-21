"""2026-12-21: the athlete asked in chat for today's 3x10 instead of the amber-trimmed 2x10 and tapped
Apply - the plan, dashboard and Intervals.icu still showed 2x10. A change applied for today itself is
the athlete's call: done as written, no amber trim on top (a pin made the day before is still trimmed)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from conftest import MONDAY, entry

from core import availability, next_session
from core.schedule import AMBER_AS_IS_NOTE, AMBER_GYM_NOTE

PIN = "Bike quality: Sweet spot 3x10 min at 235-251 W, 5 min easy between (~65 min), start with the warm-up test"
GYM = "Gym - heavy legs: Squat + split squat + calf raises, 3-4 sets of 4-8 reps (2 reps in reserve), 40-45 min"


def pinned(as_is: bool) -> dict:
    e = entry("planned", [MONDAY], session=f"{PIN} + {GYM}")
    e["parts"] = [{"kind": "bike_q", "text": PIN}, {"kind": "gym_legs", "text": GYM}]
    if as_is:
        e["as_is"] = True
    return e


def sessions(plan) -> dict:
    return {s["kind"]: s for s in plan["days"][0]["sessions"]}


def test_applied_today_is_done_as_written_on_amber(week):
    s = sessions(week(entries=[pinned(True)], readiness={"level": "amber"}))
    assert s["bike_q"]["detail"] == PIN and s["bike_q"]["note"] == AMBER_AS_IS_NOTE
    assert s["bike_q"]["adjust"] is None
    assert s["gym_legs"]["note"] is None                     # normal weights too


def test_pinned_the_day_before_is_still_trimmed(week):
    s = sessions(week(entries=[pinned(False)], readiness={"level": "amber"}))
    assert "2x10 min" in s["bike_q"]["detail"] and s["bike_q"]["adjust"] == "amber"
    assert s["gym_legs"]["note"] == AMBER_GYM_NOTE


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(availability, "PATH", str(tmp_path / "availability.json"))
    monkeypatch.setattr(availability, "LOCK_PATH", str(tmp_path / "availability.json.lock"))
    return availability


def test_re_applying_the_same_text_today_changes_the_day(store):
    """The lock re-lays today out only when its availability key changes - the same text applied
    again must still count (that was the second half of the bug)."""
    from core import today
    d = date.today()
    store.add("planned", d, 1, session=PIN)
    before = today._availability_key(d)
    store.add("planned", d, 1, session=PIN, as_is=True)
    after = today._availability_key(d)
    assert before != after and after["as_is"] is True and after["pin"] == PIN


def resolve_with(monkeypatch, day):
    today = date(2026, 12, 21)
    row = {"id": 1, "turn_id": "t", "status": "pending", "day": day, "session": PIN, "note": None,
           "parts": None, "why": "", "created_at": datetime.now(timezone.utc)}
    monkeypatch.setattr(next_session, "query", lambda sql, args=None: [row])
    monkeypatch.setattr(next_session, "_local_today", lambda: today)
    monkeypatch.setattr(next_session, "replan", lambda: None)

    class Conn:
        def cursor(self):
            class Cur:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def execute(self, *a): pass
            return Cur()
        def commit(self): pass
        def close(self): pass
    monkeypatch.setattr(next_session, "get_connection", lambda: Conn())
    saved = []
    monkeypatch.setattr(availability, "add", lambda *a, **kw: saved.append((a, kw)))
    monkeypatch.setattr(availability, "context", lambda d: {"next_training_day": today.isoformat()})
    next_session.apply_proposal(1)
    return saved[0][1]["as_is"]


def test_apply_for_today_is_as_is(monkeypatch):
    assert resolve_with(monkeypatch, date(2026, 12, 21)) is True
    assert resolve_with(monkeypatch, None) is True             # "the next session" = today


def test_apply_for_a_later_day_keeps_readiness(monkeypatch):
    assert resolve_with(monkeypatch, date(2026, 12, 22)) is False
