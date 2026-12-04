"""core/last_week.py: each planned session of a past day against what was done."""
from datetime import date

from core import last_week as L

D = date(2026, 12, 1)


def act(kind, sport, minutes, event=None, pct=None, name="x"):
    return {"day": D, "kind": kind, "sport": sport, "minutes": minutes, "event": event, "pct": pct, "name": name}


def sess(kind, sport, detail="", title=None):
    return {"kind": kind, "sport": sport, "title": title or kind, "detail": detail}


def test_grades():
    assert [L.grade(p) for p in (0, 30, 60, 80, 130, 131, None)] == \
        ["skipped", "short", "partial", "done", "done", "more", "done"]


def test_planned_minutes():
    assert L.planned_minutes("60-75 min Zone 2 (146-196 W)") == (60, 75)
    assert L.planned_minutes("Threshold 2x10 min at 267-295 W, 5 min easy between (~50 min)") == (50, 50)
    assert L.planned_minutes("40 min easy + 6x20 s strides") == (40, 40)
    # an interval session without its total: not "5 min", the pushed workout's length instead
    assert L.planned_minutes("Threshold 3x10 min, 5 min easy between") is None
    assert L.planned_minutes("Threshold 3x10 min, 5 min easy between", {"moving_time_sec": 3900}) == (65, 65)
    assert L.minutes_pct(60, (60, 75)) == 100 and L.minutes_pct(30, (60, 75)) == 50 and L.minutes_pct(150, (60, 75)) == 200


def test_pushed_workout_uses_intervals_compliance():
    rows, extra = L.match_day([sess("bike_q", "ride", "Threshold 2x10 min (~50 min)")],
                              {"bike_q": {"event_id": 7, "moving_time_sec": 3000}}, [act("ride", "ride", 61, event=7, pct=121.8)])
    assert rows[0]["how"] == "intervals" and rows[0]["pct"] == 121.8 and rows[0]["grade"] == "done" and not extra
    assert rows[0]["planned_min"] == [50, 50]


def test_minutes_partial_skipped_and_extra():
    rows, extra = L.match_day([sess("run", "run", "35-45 min easy"), sess("gym_legs", "gym", "40-45 min")], {},
                              [act("run", "run", 20), act("ride", "ride", 60)])
    assert (rows[0]["grade"], rows[0]["pct"]) == ("partial", 57)
    assert (rows[1]["grade"], rows[1]["pct"], rows[1]["done"]) == ("skipped", 0, [])
    assert [a["sport"] for a in extra] == ["ride"]


def test_easy_ride_instead_of_quality_is_easier():
    rows, _ = L.match_day([sess("bike_q", "ride", "Threshold 3x10 min (~65 min)")], {}, [act("ride", "ride", 65)])
    assert rows[0]["how"] == "sport" and rows[0]["grade"] == "easier"


def test_two_files_of_one_ride_count_together():
    rows, extra = L.match_day([sess("ride", "ride", "60-75 min Zone 2")], {},
                              [act("long_ride", "ride", 40), act("ride", "ride", 30)])
    assert rows[0]["how"] == "kind" and rows[0]["pct"] == 100 and not extra   # the only ride: both files, 70 min
    rows, extra = L.match_day([sess("ride", "ride", "60-75 min Zone 2"), sess("bike_q", "ride", "(~50 min)")], {},
                              [act("long_ride", "ride", 40), act("ride", "ride", 30)])
    assert rows[0]["done"][0]["minutes"] == 30 and rows[1]["grade"] == "easier" and not extra
    rows, extra = L.match_day([sess("ride", "ride", "60-75 min Zone 2")], {},
                              [act("long_ride", "ride", 40), act("long_ride", "ride", 30)])
    assert rows[0]["pct"] == 100 and not extra   # by sport: both files, 70 min


def test_build_week(monkeypatch):
    monkeypatch.setattr(L, "_done", lambda start, end: [act("run", "run", 40)])
    monkeypatch.setattr(L.workouts, "_load", lambda d: {"workouts": {}})
    plans = {D: {"status": "available", "version": 1, "sessions": [sess("run", "run", "35-45 min easy")]}}
    monkeypatch.setattr(L.today_plan, "load", lambda d: plans.get(d))
    out = L.build(date(2026, 12, 4))
    assert [d["date"] for d in out["days"]][0] == "2026-11-27" and out["to"] == "2026-12-03"
    day = next(d for d in out["days"] if d["date"] == D.isoformat())
    assert day["sessions"][0]["grade"] == "done" and day["source"] == "plan"
    assert out["planned"] == 1 and out["done"] == 1
    assert next(d for d in out["days"] if d["date"] == "2026-11-28")["source"] is None


def test_today_shows_once_something_was_done(monkeypatch):
    today = date(2026, 12, 4)
    monkeypatch.setattr(L.workouts, "_load", lambda d: {"workouts": {}})
    plans = {today: {"status": "available", "sessions": [sess("run_q", "run", "Hills 8x60 s (~45 min)"),
                                                         sess("gym_upper", "gym", "30-40 min")]}}
    monkeypatch.setattr(L.today_plan, "load", lambda d: plans.get(d))
    monkeypatch.setattr(L, "_done", lambda start, end: [])
    out = L.build(today)
    assert out["to"] == "2026-12-03" and not any(d["today"] for d in out["days"])
    monkeypatch.setattr(L, "_done", lambda start, end: [{**act("run_q", "run", 39), "day": today}])
    out = L.build(today)
    assert out["from"] == "2026-11-28" and out["to"] == "2026-12-04" and len(out["days"]) == 7
    day = out["days"][-1]
    assert day["today"] and [s["grade"] for s in day["sessions"]] == ["done", "pending"]
    assert out["counts"] == {"done": 1, "pending": 1}
