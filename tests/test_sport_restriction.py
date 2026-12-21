"""'No bike from the 27th to the 3rd, only running' (20.12.2026): a day can be without some sports."""
from datetime import timedelta

import pytest
from conftest import MONDAY, entry

from core import availability
from core.schedule import SPORT


def restricted(days, without):
    e = entry("restricted", days)
    e["without"] = without
    return e


def test_no_bike_days_get_no_rides(week):
    no_bike = [MONDAY + timedelta(days=i) for i in range(7)]
    plan = week(entries=[restricted(no_bike, ["ride"])])
    for d in plan["days"]:
        assert not any(SPORT[s["kind"]] == "ride" for s in d["sessions"]), d
        assert d["without"] == ["ride"]
    ks = [s["kind"] for d in plan["days"] for s in d["sessions"]]
    assert ks.count("long_run") == 1 and ks.count("run_q") == 1   # running stays as planned
    assert any(SPORT[s["kind"]] == "gym" for d in plan["days"] for s in d["sessions"])


def test_rides_move_to_the_days_with_a_bike(week):
    no_bike = [MONDAY + timedelta(days=i) for i in range(3, 7)]   # Thu-Sun without the bike
    plan = week(entries=[restricted(no_bike, ["ride"])])
    rides = [d["date"] for d in plan["days"] for s in d["sessions"] if SPORT[s["kind"]] == "ride"]
    assert rides and all(d < (MONDAY + timedelta(days=3)).isoformat() for d in rides)


def test_no_gym_access(week):
    plan = week(entries=[restricted([MONDAY + timedelta(days=i) for i in range(7)], ["gym"])])
    assert not any(SPORT[s["kind"]] == "gym" for d in plan["days"] for s in d["sessions"])


def test_restriction_and_time_limit_together(week):
    day = MONDAY + timedelta(days=1)
    plan = week(entries=[entry("limited", [day], max_minutes=45), restricted([day], ["ride"])])
    d = next(x for x in plan["days"] if x["date"] == day.isoformat())
    assert d["max_minutes"] == 45 and d["without"] == ["ride"]
    assert not any(SPORT[s["kind"]] == "ride" for s in d["sessions"])


def test_summary_says_no_bike(week):
    from core.schedule import summary
    plan = week(entries=[restricted([MONDAY], ["ride"])])
    assert "[no bike]" in summary(plan).splitlines()[0]


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(availability, "PATH", str(tmp_path / "availability.json"))
    monkeypatch.setattr(availability, "LOCK_PATH", str(tmp_path / "availability.json.lock"))
    return availability


def test_layers_dont_replace_each_other(store):
    from datetime import date
    start = date.today() + timedelta(days=1)
    store.add("restricted", start, 8, without=["ride"])
    store.add("limited", start, 2, max_minutes=45)                    # later: time limit on the same dates
    assert store.without(start) == {"ride"} and store.day_status(start)["max_minutes"] == 45
    store.add("restricted", start, 1, without=["gym"])                # a newer restriction replaces the old
    assert store.without(start) == {"gym"} and store.without(start + timedelta(days=1)) == {"ride"}
    assert store.day_status(start + timedelta(days=5)) is None        # restriction isn't a day status


def test_restricted_needs_sports(store):
    from datetime import date
    with pytest.raises(ValueError):
        store.add("restricted", date.today(), 1)
    with pytest.raises(ValueError):
        store.add("restricted", date.today(), 1, without=["ride", "run", "gym"])


def test_no_gym_today_after_training_drops_the_kept_gym(week, today_plan):
    """2026-12-21: 'I won't manage the gym today' after the morning ride - heavy legs stayed on the
    dashboard and Intervals.icu, because today's kept sessions ignored the restriction."""
    from conftest import done
    today_plan[MONDAY] = ["bike_q", "gym_legs"]
    plan = week(done=[done(MONDAY, "bike_q")], entries=[restricted([MONDAY], ["gym"])])
    first = plan["days"][0]
    assert first["date"] == MONDAY.isoformat() and first["sessions"] == []
    assert not any(SPORT[s["kind"]] == "gym" for d in plan["days"][:1] for s in d["sessions"])


def test_gym_counts_against_a_limited_day(week):
    """2026-12-21: heavy legs (40-45 min) went on a 45-min day on top of the sweet spot ride."""
    days = [MONDAY + timedelta(days=i) for i in range(7)]
    plan = week(entries=[entry("limited", days, max_minutes=45)])
    for d in plan["days"]:
        from core.schedule import GYM_NEEDS, NEEDS
        used = sum(NEEDS.get(s["kind"], 0) for s in d["sessions"]) + sum(
            GYM_NEEDS.get(s["kind"], 0) for s in d["sessions"])
        assert used <= 45, d


def test_lock_with_a_restricted_sport_is_laid_out_again(monkeypatch):
    from datetime import date
    from core import today
    d = date(2026, 12, 21)
    avail = {"status": None, "max_minutes": None, "pin": None, "without": ["gym"]}
    lock = {"date": d.isoformat(), "version": 3, "level": "green", "availability": dict(avail), "history": [],
            "sessions": [{"kind": "gym_legs", "sport": "gym", "title": "Gym - heavy legs", "detail": "x", "note": None}]}
    saved = []
    monkeypatch.setattr(today, "load", lambda d=None: lock)
    monkeypatch.setattr(today, "_save", lambda p: saved.append(p))
    monkeypatch.setattr(today, "_readiness", lambda: {"level": "green", "verdict": "ok"})
    monkeypatch.setattr(today, "_availability_key", lambda d: dict(avail))
    monkeypatch.setattr(today, "_day", lambda d, r, use_lock: {"status": "available", "max_minutes": None, "sessions": []})
    import core.schedule as sch
    monkeypatch.setattr(sch, "kinds_left", lambda d, ks: ks)
    out = today.check(d)
    assert out and out["plan"]["sessions"] == [] and out["plan"]["version"] == 4
    assert out["reason"] == "today's availability rules out a locked session"


def test_relaid_lock_keeps_what_was_done_today(monkeypatch):
    """2026-12-21: re-laid out after the ride, the lock lost the ride - the Last 7 days card showed
    today as rest with the ride as an extra instead of Bike quality done."""
    from datetime import date
    from core import today
    d = date(2026, 12, 21)
    ride = {"kind": "bike_q", "sport": "ride", "title": "Bike quality", "detail": "3x10", "note": None}
    gym = {"kind": "gym_legs", "sport": "gym", "title": "Gym - heavy legs", "detail": "x", "note": None}
    lock = {"date": d.isoformat(), "version": 2, "level": "green", "availability": {"pin": "x"}, "history": [],
            "sessions": [ride, gym]}
    monkeypatch.setattr(today, "load", lambda d=None: lock)
    monkeypatch.setattr(today, "_save", lambda p: None)
    monkeypatch.setattr(today, "_readiness", lambda: {"level": "green", "verdict": "ok"})
    monkeypatch.setattr(today, "_availability_key", lambda d: {"pin": None, "without": ["gym"]})
    monkeypatch.setattr(today, "_day", lambda d, r, use_lock: {"status": "available", "max_minutes": None, "sessions": []})
    import core.schedule as sch
    monkeypatch.setattr(sch, "kinds_left", lambda d, ks: [k for k in ks if k != "bike_q"])   # the ride is done
    out = today.check(d)
    assert [s["kind"] for s in out["plan"]["sessions"]] == ["bike_q"]
    assert out["before"].startswith("Gym")
