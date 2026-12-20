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
