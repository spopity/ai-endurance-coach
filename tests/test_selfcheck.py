"""Structured pins (core/schedule.make_parts), the self-check rules (core/selfcheck.py), the replay
keys (core/replay.py) and the night-arrival log (core/night_arrival.py) - on made-up data."""
import json
from datetime import date, datetime, timedelta

import pytest
from conftest import MONDAY, day_index, entry

from core import replay, schedule, selfcheck
from core.schedule import make_parts, parts_label, pin_parts


# --- structured pins ---

def test_make_parts_from_the_coach():
    parts = make_parts("Ride: ramp test, +20 W every minute", "ftp_test", "Light full body 30 min, nothing heavy")
    assert [p["kind"] for p in parts] == ["ftp_test", "gym_upper"]
    assert parts_label(parts) == "FTP ramp test + Gym - light"
    assert [p["kind"] for p in make_parts("Squats 5x5 heavy", "gym_legs")] == ["gym_legs"]
    assert make_parts("Run 40 min", "run", "Core 20 min", "gym_core")[1]["kind"] == "gym_core"


def test_make_parts_refuses_nonsense():
    with pytest.raises(ValueError):
        make_parts("Something", "swim")
    with pytest.raises(ValueError):
        make_parts("Ride 2 h", "long_ride", "Run 30 min", "run")      # two endurance sessions
    with pytest.raises(ValueError):
        make_parts("Gym legs", "gym_legs", "More legs", "gym_legs")


def test_make_parts_without_a_kind_reads_the_text():
    assert [p["kind"] for p in make_parts("Easy run 40 min + Gym - upper body 30 min")] == ["run", "gym_upper"]


def test_stored_parts_win_over_the_text():
    """Words that would be misread ("legs" in a ride) don't matter once the coach said the kind."""
    pin = {"session": "Tempo ride with fresh legs, 3x15 min", "parts": [{"kind": "ride", "text": "Easy spin"}]}
    assert pin_parts(pin) == {"ride": "Easy spin"}
    assert pin_parts({"session": "Easy run 40 min"}) == {"run": "Easy run 40 min"}      # an older pin
    assert pin_parts({"session": "Easy run", "parts": [{"kind": "bogus", "text": "x"}]}) == {"run": "Easy run"}


def test_plan_follows_the_parts(week):
    thu = MONDAY + timedelta(days=3)
    e = entry("planned", [thu], session="Legs feel heavy - something easy on the bike, then core")
    e["parts"] = [{"kind": "ride", "text": "Easy ride 45 min"}, {"kind": "gym_core", "text": "Core 20 min"}]
    plan = week(entries=[e])
    d = plan["days"][day_index(plan, thu)]
    assert [(s["kind"], s["detail"], s["pinned"]) for s in d["sessions"]] == [
        ("ride", "Easy ride 45 min", True), ("gym_core", "Core 20 min", True)]


def test_availability_freezes_the_reading(tmp_path, monkeypatch):
    from core import availability
    monkeypatch.setattr(availability, "PATH", str(tmp_path / "a.json"))
    monkeypatch.setattr(availability, "LOCK_PATH", str(tmp_path / "a.lock"))
    e = availability.add("planned", date.today(), 1, session="Easy run 40 min + Gym upper 30 min")
    assert [p["kind"] for p in e["parts"]] == ["run", "gym_upper"]
    e = availability.add("planned", date.today(), 1, session="anything",
                         parts=[{"kind": "ftp_test", "text": "Ramp test"}])
    assert e["parts"] == [{"kind": "ftp_test", "text": "Ramp test"}]
    with pytest.raises(ValueError):
        availability.add("planned", date.today(), 1, session="x", parts=[{"kind": "nap", "text": "x"}])


# --- the self-check rules ---

def _session(kind, detail="Something 45 min", pinned=False):
    return {"kind": kind, "sport": schedule.SPORT[kind], "title": schedule.TITLES[kind], "detail": detail,
            "pinned": pinned, "hard": kind in schedule.HARD}


def _plan(days, dropped=()):
    start = MONDAY
    return {"locked": False, "dropped": list(dropped), "weeks": [],
            "days": [{"date": (start + timedelta(days=i)).isoformat(), "weekday": "x", "status": st,
                      "max_minutes": None, "sessions": ss} for i, (st, ss) in enumerate(days)]}


def _check(monkeypatch, plan, entries=()):
    from core import availability
    monkeypatch.setattr(availability, "load", lambda *a, **k: {"entries": list(entries), "history": []})
    monkeypatch.setattr(schedule, "_done", lambda a, b: [])
    r = selfcheck._Report()
    selfcheck.check_days(r, plan, "plan", MONDAY - timedelta(days=7))
    return sorted({p["check"] for p in r.problems})


def test_a_sane_week_passes(monkeypatch):
    plan = _plan([("available", [_session("bike_q"), _session("gym_legs")]), ("available", [_session("run")]),
                  ("available", [_session("run_q")]), ("available", [])])
    assert _check(monkeypatch, plan) == []


def test_rules_that_must_hold(monkeypatch):
    assert _check(monkeypatch, _plan([("sick", [_session("run")])])) == ["training on a day off"]
    assert _check(monkeypatch, _plan([("available", [_session("run"), _session("ride")])])) == ["two endurance sessions"]
    assert _check(monkeypatch, _plan([("available", [_session("bike_q")]), ("available", [_session("run_q")])])) == \
        ["hard days back to back"]
    assert _check(monkeypatch, _plan([("available", [_session("bike_q", pinned=True)]),
                                      ("available", [_session("run_q")])])) == [], "the athlete pinned it"
    assert _check(monkeypatch, _plan([("available", [_session("ride", "Easy None min")])])) == ["broken text"]
    assert _check(monkeypatch, _plan([("available", [])], dropped=[{"week": "x", "session": "FTP test"}])) == \
        ["test dropped"]


def test_a_pin_missing_from_its_day(monkeypatch):
    pin = entry("planned", [MONDAY], session="Ramp test")
    pin["parts"] = [{"kind": "ftp_test", "text": "Ramp test"}, {"kind": "gym_upper", "text": "Light gym"}]
    plan = _plan([("available", [_session("ftp_test", pinned=True)])])
    assert _check(monkeypatch, plan, [pin]) == ["pin not honoured"]


def test_a_misread_pin(monkeypatch):
    """The 2026-12-08 bug: the words name a ride test, the reading has neither."""
    from core import availability
    pin = entry("planned", [MONDAY], session="Ride - FTP ramp test (~45 min). Later: light full-body strength")
    pin["parts"] = [{"kind": "gym_legs", "text": pin["session"]}]
    monkeypatch.setattr(availability, "load", lambda *a, **k: {"entries": [pin], "history": []})
    r = selfcheck._Report()
    selfcheck.check_pin_reading(r, _plan([("available", [_session("gym_legs", pinned=True)])]))
    assert [p["check"] for p in r.problems] == ["pin misread", "pin misread"]   # no test, no ride
    pin["parts"] = [{"kind": "ftp_test", "text": "Ride - FTP ramp test"}, {"kind": "gym_upper", "text": "light"}]
    r = selfcheck._Report()
    selfcheck.check_pin_reading(r, _plan([("available", [])]))
    assert r.problems == []
    pin["session"], pin["parts"] = "Long ride 90 min - no FTP test today, the test is on Thursday", None
    r = selfcheck._Report()
    selfcheck.check_pin_reading(r, _plan([("available", [])]))
    assert r.problems == []


def test_a_crashing_check_is_a_problem():
    r = selfcheck._Report()
    r.guard("boom", lambda: 1 / 0)
    assert r.problems[0]["check"] == "boom" and "ZeroDivisionError" in r.problems[0]["text"]


def test_report_text():
    assert "everything agrees" in selfcheck.text({"problems": [], "notices": []})
    t = selfcheck.text({"problems": [{"check": "pin not honoured", "day": "2026-12-10", "text": "x"}], "notices": []})
    assert "1 problem" in t and "(2026-12-10)" in t


# --- replay keys ---

def test_replay_keys_ignore_set_order_and_round_trip():
    a = replay._key("SELECT 1 WHERE t = ANY(%s)", (["Ride", "Run"], date(2026, 12, 8)))
    b = replay._key("SELECT  1\n WHERE t = ANY(%s)", (["Run", "Ride"], date(2026, 12, 8)))
    assert a == b
    rows = [{"day": date(2026, 12, 8), "at": datetime(2026, 12, 8, 7, 0), "x": 1.5}]
    assert json.loads(json.dumps(rows, default=replay._enc), object_hook=replay._dec) == rows


def test_replay_writes_go_nowhere_and_misses_say_so():
    cur = replay._FakeConn({}).cursor()
    cur.execute("UPDATE activities SET x = 1")
    assert cur.fetchall() == []
    with pytest.raises(replay.ReplayMiss):
        cur.execute("SELECT 2")


# --- night arrival ---

def test_night_arrival_summary(tmp_path, monkeypatch):
    from core import night_arrival
    monkeypatch.setattr(night_arrival, "PATH", str(tmp_path / "n.json"))
    data = {
        "2026-12-06": {"woke": "2026-12-06T07:00+01:00", "sleep": "2026-12-06T08:30+01:00",
                       "hrv": "2026-12-06T08:30+01:00", "decided": "2026-12-06T08:00+01:00"},
        "2026-12-07": {"woke": "2026-12-07T06:30+01:00", "sleep": "2026-12-07T07:00+01:00",
                       "hrv": "2026-12-07T07:30+01:00", "decided": "2026-12-07T08:00+01:00"},
    }
    (tmp_path / "n.json").write_text(json.dumps(data))
    s = night_arrival.summary(14, date(2026, 12, 8))
    assert s["in_before_decision"] == "1/2" and s["late"] == ["2026-12-06"]
    assert s["lag_after_waking_min"] == 75   # median of 90 and 60
    assert s["arrived_at"] == "08:00" and s["decided_at"] == "08:00"


def test_looking_ahead_never_archives_current_entries(tmp_path, monkeypatch):
    """2026-12-08: availability.load(14 Dec) moved the pins of 9 and 10 Dec into history."""
    from core import availability
    monkeypatch.setattr(availability, "PATH", str(tmp_path / "a.json"))
    monkeypatch.setattr(availability, "LOCK_PATH", str(tmp_path / "a.lock"))
    tomorrow = date.today() + timedelta(days=1)
    availability.add("planned", tomorrow, 1, session="Easy run 40 min")
    data = availability.load(date.today() + timedelta(days=10))
    assert [e["dates"] for e in data["entries"]] == [[tomorrow.isoformat()]] and data["history"] == []
    assert availability.planned_session(tomorrow)["session"] == "Easy run 40 min"
    r = selfcheck._Report()
    selfcheck.check_availability(r, date.today())
    assert r.problems == []
    with availability._locked():
        raw = availability._read_raw()
        raw["history"], raw["entries"] = raw["entries"], []
        availability._write_raw(raw)
    selfcheck.check_availability(r, date.today())
    assert [p["check"] for p in r.problems] == ["availability archived early"]
