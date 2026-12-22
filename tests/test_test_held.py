"""2026-12-21: the week card showed a CS test ('catching up a missed test') that the 7-day plan had held
back - running limited after a +79% week. The card and the plan now agree: a held test says so, with why.
And a test left as 'Morning Run' still counts as a test (from the planned workout, core/fitness_tests)."""
from datetime import date, timedelta

from conftest import MONDAY

from core import plan as plan_mod, schedule

DELOAD_MIX = {"endurance": 3, "run": 2, "weights": 2}
AFTER_RECOVERY = {MONDAY - timedelta(days=7): ("Recovery", True, DELOAD_MIX)}
LIMITED = {"level": "green", "running": {"limit": "no_hard_run", "reasons": ["Run volume +79% (29 km vs 16 km/wk)"]}}


def test_held_test_is_in_the_plan_output_with_why(week):
    p = week(last_run_test=None, weeks=AFTER_RECOVERY, readiness=LIMITED)
    assert not any(s["kind"] == "run_test" for d in p["days"] for s in d["sessions"])
    t = p["weeks"][0]["test"]
    assert t == {"test": "run_test", "planned": False,
                 "held": "running is limited this week (Run volume +79% (29 km vs 16 km/wk))"}


def test_placed_test_is_planned(week):
    p = week(last_run_test=None, weeks=AFTER_RECOVERY)
    assert p["weeks"][0]["test"] == {"test": "run_test", "planned": True}


def test_no_test_week_has_none(week):
    assert week()["weeks"][0]["test"] is None


def cal(week_iso):
    return [{"week": week_iso, "test": "run_test", "title": "CS test (run)", "why": "catching up"},
            {"week": "2027-02-01", "test": "run_test", "title": "CS test (run)", "why": "first loading"}]


def test_week_card_follows_the_plan(monkeypatch):
    mon = date(2026, 12, 21)
    held = {"weeks": [{"monday": mon.isoformat(), "test": {"test": "run_test", "planned": False, "held": "why"}}]}
    monkeypatch.setattr(schedule, "week_ahead", lambda: held)
    out = plan_mod._this_week_tests(cal(mon.isoformat()), mon)
    assert out[0]["held"] == "why" and out[0]["why"] == "catching up" and out[1]["week"] == "2027-02-01"
    # the plan has no test this week (done already, say): the card doesn't invent one
    monkeypatch.setattr(schedule, "week_ahead", lambda: {"weeks": [{"monday": mon.isoformat(), "test": None}]})
    assert [x["week"] for x in plan_mod._this_week_tests(cal(mon.isoformat()), mon)] == ["2027-02-01"]
    # the plan unavailable: the calendar as it was
    monkeypatch.setattr(schedule, "week_ahead", lambda: 1 / 0)
    assert len(plan_mod._this_week_tests(cal(mon.isoformat()), mon)) == 2


def test_recorded_test_counts_without_the_name():
    rec = [{"kind": "cs", "day": date(2026, 12, 18), "valid": True}]
    assert schedule._last_test([], {"cs"}, rec) == date(2026, 12, 18)          # left as 'Morning Run'
    assert schedule._last_test([date(2026, 10, 1)], {"cs"}, rec) == date(2026, 12, 18)


def test_unusable_test_is_still_due():
    rec = [{"kind": "cs", "day": date(2026, 12, 18), "valid": False}]
    assert schedule._last_test([], {"cs"}, rec) is None
    assert schedule._last_test([date(2026, 12, 18)], {"cs"}, rec) is None    # named 'CS test', still unusable
    assert schedule._last_test([date(2026, 12, 18), date(2026, 9, 1)], {"cs"}, rec) == date(2026, 9, 1)
    assert schedule._last_test([date(2026, 12, 10)], {"ramp", "ftp20"}, rec) == date(2026, 12, 10)  # other kind


def test_test_held_by_an_amber_first_day_says_readiness(week):
    """2026-12-22: the long ride done, amber after it, the rest of the week too short for the test -
    it was held by readiness, not lost for room (the self-check took it for a dropped test)."""
    off = [{"id": "x", "kind": "unavailable", "max_minutes": None, "created_at": "2026-12-01T00:00:00+00:00",
            "dates": [(MONDAY + timedelta(days=i)).isoformat() for i in range(1, 7)]}]
    p = week(last_run_test=None, weeks=AFTER_RECOVERY, entries=off, mix={"run": 2}, readiness={"level": "amber"})
    assert p["weeks"][0]["test"]["held"] == "readiness is amber - a test needs fresh legs"
    p = week(last_run_test=None, weeks=AFTER_RECOVERY, entries=off, mix={"run": 2})
    assert p["weeks"][0]["test"] == {"test": "run_test", "planned": True}
