from datetime import datetime, timedelta, timezone

from core.workout_review import checks, parse, settling, stale

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def ride(**kw):
    a = {"type": "VirtualRide", "moving_time_sec": 3900, "intensity_factor": 0.64, "decoupling_pct": 1.0,
         "power_zones": [{"id": "Z2", "secs": 3500}], "hr_zones": None}
    return {**a, **kw}


def test_parse_two_lines():
    assert parse("Verdict: watch\nReview: Cut the last rep short.\nIt happens.") == ("watch", "Cut the last rep short. It happens.")
    assert parse("**Verdict:** good\n**Review:** Nailed it.") == ("good", "Nailed it.")
    assert parse("Review: no verdict given") == ("note", "no verdict given")
    assert parse("Summary: a long chat reply") is None


def test_stale_and_settling():
    assert stale({"review": None, "review_at": None})
    assert not stale({"review": "ok", "review_at": NOW, "feedback_at": None})
    assert stale({"review": "ok", "review_at": NOW, "feedback_at": NOW + timedelta(minutes=5)})
    assert settling({"created_at": NOW - timedelta(minutes=5)}, NOW)
    assert not settling({"created_at": NOW - timedelta(minutes=30)}, NOW)


def test_easy_ride_done_as_planned():
    out = checks(ride(), {"name": "Endurance ride 65 min (AI coach)", "compliance": 100.0})
    assert out == ["100% of the pushed workout done - as planned."]


def test_easy_ride_ridden_too_hard_and_cut_short():
    out = checks(ride(intensity_factor=0.82), {"name": "Endurance ride 65 min (AI coach)", "compliance": 70.0})
    assert any("not completed" in c for c in out)
    assert any("IF 0.82" in c for c in out)


def test_drift_judged_lightly_on_quality():
    sst = ride(decoupling_pct=6.7, power_zones=[{"id": "SS", "secs": 1800}])
    out = checks(sst, {"name": "Bike quality: Sweet spot (AI coach)", "compliance": 96.9}, rpe=3, legs="normal")
    assert any("judge it lightly" in c for c in out)
    assert not any("IF" in c for c in out)   # a quality ride isn't held to Zone 2


def test_test_session_isnt_flagged_for_compliance_or_rpe():
    out = checks(ride(), {"name": "FTP ramp test (AI coach)", "compliance": 74.6}, rpe=10, legs="heavy")
    assert not any("not completed" in c or "RPE" in c for c in out)
    assert "Legs felt heavy afterwards." in out


def test_easy_run_run_hard():
    run = {"type": "Run", "moving_time_sec": 2400, "hr_zones": [600, 600, 900, 300, 0], "power_zones": None}
    out = checks(run, {"name": "Easy run 40 min (AI coach)", "compliance": 95.0})
    assert any("easy run" in c for c in out)


def test_unplanned_session():
    assert checks(ride(), None)[0].startswith("Not done from a pushed workout")
