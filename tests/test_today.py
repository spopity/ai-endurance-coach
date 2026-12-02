"""Today's locked plan (core/today.py): decided once in the morning, the same everywhere, changed
only by a real event."""
import pytest

from conftest import MONDAY, entry
from core import schedule, today as T


@pytest.fixture
def day(week, monkeypatch):
    """A Monday with a pinned bike quality session; readiness, entries and done sessions can be
    changed in place (the week fixture's patched inputs read the same lists)."""
    pin = "Bike quality: Threshold 3x10 min at 267-295 W, 5 min easy between (~65 min)"
    state = {"readiness": {"level": "green", "verdict": "Good to go"},
             "entries": [entry("planned", [MONDAY], session=pin)], "done": []}
    week(today=MONDAY, entries=state["entries"], done=state["done"])
    monkeypatch.setattr(T, "local_today", lambda: MONDAY)
    monkeypatch.setattr(T, "_readiness", lambda: state["readiness"])

    def plan():
        return schedule.build(MONDAY, readiness=state["readiness"])
    return state, plan


def sessions(plan):
    return [(s["kind"], s["detail"]) for s in plan["days"][0]["sessions"]]


def test_the_morning_decision_holds_when_the_numbers_improve(day):
    state, plan = day
    state["readiness"] = {"level": "amber", "verdict": "trim"}
    locked = T.decide()
    assert locked["version"] == 1 and "2x10 min" in locked["sessions"][0]["detail"]
    state["readiness"] = {"level": "green", "verdict": "Good to go"}   # a later sync looks better
    assert T.check() is None
    assert "2x10 min" in sessions(plan())[0][1]                         # the plan still shows the lock
    assert T.decide()["version"] == 1                                   # deciding again changes nothing


def test_worse_readiness_changes_the_day_once(day):
    state, plan = day
    T.decide()
    assert T.check() is None                                             # nothing happened
    state["readiness"] = {"level": "amber", "verdict": "very tired after a rough night"}
    change = T.check()
    assert change and change["plan"]["version"] == 2 and "readiness is amber" in change["reason"]
    assert "3x10" in change["before"] and "2x10" in T.summary(change["plan"]["sessions"])
    assert T.check() is None                                             # already applied: no second change
    assert [h["version"] for h in T.load()["history"]] == [1, 2]


def test_an_availability_change_today_re_plans(day):
    state, plan = day
    T.decide()
    state["entries"][:] = [entry("sick", [MONDAY])]
    change = T.check()
    assert change and change["plan"]["sessions"] == [] and "availability" in change["reason"]


def test_message_is_behind_after_a_change(day):
    state, plan = day
    T.decide()
    T.set_message(1, 99, 1)
    assert T.message_behind() is None
    state["readiness"] = {"level": "red", "verdict": "ill"}
    T.check()
    assert T.message_behind()["version"] == 2


def test_a_done_session_leaves_the_rest_of_the_lock(day):
    from conftest import done
    state, plan = day
    state["entries"].clear()
    T.decide()
    kinds = [k for k, _ in sessions(plan())]
    assert "bike_q" in kinds and "gym_legs" in kinds
    state["done"].append(done(MONDAY, "bike_q"))
    after = sessions(plan())
    assert [k for k, _ in after] == ["gym_legs"]
    assert T.check() is None


def test_the_next_session_line_is_todays_locked_plan(day, monkeypatch):
    from core import next_session
    state, plan = day
    monkeypatch.setattr(schedule, "_today", lambda: MONDAY)
    assert next_session.code_session()["provisional"]                    # before the morning check
    state["readiness"] = {"level": "amber", "verdict": "trim"}
    T.decide()
    nxt = next_session.code_session()
    assert nxt["today"] and not nxt["provisional"]
    assert "2x10 min" in nxt["line"] and "one rep fewer (3x10 -> 2x10)" in nxt["line"]


def test_the_morning_message_shows_the_version_and_one_set_of_numbers():
    from core.briefing import morning_message, today_section
    w = {"kind": "bike_q", "sport": "ride", "title": "Bike quality", "name": "Bike quality: Threshold 2x10 (AI coach)",
         "moving_time_sec": 3000, "status": "draft", "in_plan": True,
         "description": "amber readiness: one rep fewer (3x10 -> 2x10)\nFuel: water\n\nMain set 2x\n- 10m 95-105%"}
    plan = {"version": 1, "history": [{"at": "2026-12-02T07:40+01:00", "reason": "morning check"}],
            "why": "Amber: keep the quality, one rep fewer.", "missing": [], "decided_at": "2026-12-02T07:40+01:00"}
    text = today_section(plan, {"workouts": [w]})
    assert "**Bike quality: Threshold 2x10** · 50 min" in text and "3x10 min" not in text.replace("3x10 -> 2x10", "")
    assert "provisional" not in text and "*Amber: keep the quality, one rep fewer.*" in text
    plan2 = dict(plan, version=2, history=plan["history"] + [{"at": "2026-12-02T09:12+01:00",
                                                                "reason": "readiness is red now (ill)"}])
    assert "updated 09:12 (v2): readiness is red now (ill)" in today_section(plan2, {"workouts": []})
    assert "provisional" in today_section(None, {"workouts": [w]})
    long = morning_message("x" * 3800, plan, {"workouts": [w]})
    assert "Main set" not in long and "/workout" in long                 # too long: steps left out


def test_red_after_amber_never_makes_the_day_longer(day):
    """Simulated on live data: the red re-plan kept "at most 45 min" in the text but lost the cap,
    so the ride went from 55 to 65 min."""
    from core import workouts as W
    state, plan = day
    state["entries"].clear()
    state["readiness"] = {"level": "amber", "verdict": "trim"}
    T.decide()
    state["readiness"] = {"level": "red", "verdict": "very tired after a rough night, HRV below normal"}
    assert T.check()
    d0 = plan()["days"][0]
    assert d0["max_minutes"] == 45 and not any(s["hard"] and s["sport"] != "gym" for s in d0["sessions"])
    for s in d0["sessions"]:
        if s["sport"] != "gym":
            assert W.build_workout(s, d0, {})["moving_time_sec"] <= 45 * 60
