"""The goal-gap lever (core/goals.py) and its weekly-review proposal (core/weekly_review.py)."""
from datetime import date, timedelta

from core import goals, weekly_review

LEVER = {"goal": "ftp", "lever": "bike_quality", "from": "2026-12-14", "until": "2027-01-10", "why": "x"}
BUILD_ONE_Q = {"endurance": 3, "sst": 1, "vo2": 0, "run": 3, "weights": 2}
BUILD_TWO_Q = {"endurance": 2, "sst": 2, "vo2": 0, "run": 3, "weights": 2}
MON = date(2026, 12, 14)


def test_lever_turns_an_easy_ride_into_quality():
    out = goals.apply_lever(BUILD_ONE_Q, MON, False, "Build", "dual", active=LEVER)
    assert out == {**BUILD_ONE_Q, "endurance": 2, "sst": 2}
    assert sum(out[k] for k in ("endurance", "sst", "vo2")) == 4, "same number of rides"


def test_lever_respects_the_cap_and_the_easy_weeks():
    assert goals.apply_lever(BUILD_TWO_Q, MON, False, "Build", "dual", active=LEVER) == BUILD_TWO_Q
    assert goals.apply_lever(BUILD_ONE_Q, MON, True, "Recovery", "dual", active=LEVER) == BUILD_ONE_Q
    assert goals.apply_lever(BUILD_ONE_Q, MON, False, "Taper", "dual", active=LEVER) == BUILD_ONE_Q
    assert goals.apply_lever({**BUILD_ONE_Q, "endurance": 1}, MON, False, "Build", "dual", active=LEVER)["sst"] == 1
    # cycling focus allows a third quality ride
    assert goals.apply_lever(BUILD_TWO_Q, MON, False, "Build", "cycling", active=LEVER)["sst"] == 3


def test_no_lever_no_change(monkeypatch):
    monkeypatch.setattr(goals, "_settings", lambda key: None)
    assert goals.apply_lever(BUILD_ONE_Q, MON, False, "Build", "dual") == BUILD_ONE_Q


def test_lever_window(monkeypatch):
    monkeypatch.setattr(goals, "_settings", lambda key: LEVER)
    assert goals.lever(date(2026, 12, 13)) is None
    assert goals.lever(date(2026, 12, 14)) == LEVER and goals.lever(date(2027, 1, 10)) == LEVER
    assert goals.lever(date(2027, 1, 11)) is None
    assert goals.lever_pending(date(2026, 12, 10)) == LEVER, "applied, starting next Monday"


GAP = {"goal": "ftp", "now": 250, "path_now": 262, "then": 252, "path_then": 259, "per_week": 1.7, "weeks_left": 20,
       "text": "FTP goal behind its path for 2+ weeks: 250 W vs 262 W"}


def test_review_proposes_the_lever_only_with_a_lasting_gap(monkeypatch):
    sunday = date(2026, 12, 13)
    monkeypatch.setattr(goals, "lever_weeks", lambda start, weeks=4: ["2026-12-14", "2027-01-04"])
    p = weekly_review._lever_proposal({"goal_gap": GAP, "goal_lever": None}, sunday)
    assert p["action"] == "goal_lever" and p["by_code"] and p["params"]["weeks"] == 4
    assert "14 Dec, 04 Jan" in p["why"] and "250 W" in p["why"]
    assert weekly_review._lever_proposal({"goal_gap": None}, sunday) is None
    assert weekly_review._lever_proposal({"goal_gap": GAP, "goal_lever": LEVER}, sunday) is None
    monkeypatch.setattr(goals, "lever_weeks", lambda start, weeks=4: [])
    assert weekly_review._lever_proposal({"goal_gap": GAP}, sunday) is None, "nothing it would change"


def test_only_code_proposes_a_lever(monkeypatch):
    monkeypatch.setattr(goals, "lever_pending", lambda today=None: None)
    p = {"action": "goal_lever", "params": {"goal": "ftp", "lever": "bike_quality", "weeks": 4}}
    assert weekly_review._validate(p, date(2026, 12, 13)) == "only code proposes a goal lever"
    assert weekly_review._validate({**p, "by_code": True}, date(2026, 12, 13)) is None
    monkeypatch.setattr(goals, "lever_pending", lambda today=None: LEVER)
    assert weekly_review._validate({**p, "by_code": True}, date(2026, 12, 13)) == "a goal lever is already running"


def test_gap_needs_two_weeks(monkeypatch):
    goal = {"start": "2026-11-01", "by": "2027-04-30", "target_w": 300, "above": True, "start_w": 270}
    monkeypatch.setattr(goals, "load", lambda: {"ftp": goal})
    monkeypatch.setattr(goals, "current", lambda: {"ftp": {"status": "behind", "measured": 250, "expected": 262,
                                                            "per_week": 1.7, "weeks_left": 20}})
    today = date(2026, 12, 20)
    monkeypatch.setattr(goals, "ftp_on_day", lambda d: 285.0)     # on its path two weeks ago
    assert goals.goal_gap(today) is None
    monkeypatch.setattr(goals, "ftp_on_day", lambda d: 249.0)     # behind then too
    g = goals.goal_gap(today)
    assert g and g["then"] == 249 and g["now"] == 250
    assert (today - timedelta(days=goals.GAP_DAYS)) == date(2026, 12, 6)
