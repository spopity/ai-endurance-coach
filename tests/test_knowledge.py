"""The Knowledge page (core/knowledge.py): every topic has its text, the athlete's numbers come from
code, and one topic failing never breaks the page."""
from datetime import date, timedelta

from core import knowledge as K

TODAY = date(2026, 12, 22)


def ride(day, **kw):
    base = {"external_id": f"i{day}", "name": "TrainingPeaks Virtual - Workout: Endurance (AI coach)",
            "type": "VirtualRide", "day": day, "moving_time_sec": 7200, "avg_power_w": 180,
            "normalized_power_w": 190, "intensity_factor": 0.7, "variability_index": 1.03,
            "efficiency_factor": 1.4, "decoupling_pct": 3.0, "avg_hr": 135, "avg_cadence": 88,
            "avg_lr_balance": 50.0, "training_load": 90, "distance_m": 60000, "average_speed_mps": 8.3,
            "eftp": 248, "w_prime": 21000, "wbal_depletion": None, "carbs": 280, "gap": None, "stride": None,
            "zones": [{"id": "SS", "secs": 600}], "hr_zones": [5000, 1500, 300, 200, 0, 0, 0],
            "steady_decoupling_pct": None, "work_fade_pct": None, "work_hr_drift_bpm": None,
            "kj_before_work": None, "work_found": None}
    return {**base, **kw}


def ctx(acts=(), daily=(), profile=None):
    return {"today": TODAY, "acts": list(acts), "daily": list(daily),
            "profile": profile or {"ftp": 250, "weight_kg": 70.0, "eftp": 248, "w_prime_j": 21000,
                                   "p_max_w": 800, "ftp_source": "set", "ftp_updated": "2026-12-10"}}


def test_every_topic_has_text_and_a_number_function():
    assert set(K.TOPICS) == set(K.YOURS)
    groups = {g for g, _ in K.GROUPS}
    for tid, (group, title, what, pros, read) in K.TOPICS.items():
        assert group in groups and title and what and pros and read, tid


def test_a_failing_topic_leaves_the_page(monkeypatch):
    monkeypatch.setattr(K, "_activities", lambda: [])
    monkeypatch.setattr(K, "_profile", lambda: {})
    monkeypatch.setattr(K, "_daily", lambda: [])
    monkeypatch.setitem(K.YOURS, "ftp", lambda c: 1 / 0)
    p = K.page(TODAY)
    assert len(p["topics"]) == len(K.TOPICS) and all(t["yours"] is None for t in p["topics"] if t["id"] == "ftp")


def test_ftp_in_w_per_kg_and_eftp_check():
    y = K._ftp(ctx(profile={"ftp": 250, "weight_kg": 70.0, "eftp": 270, "ftp_source": "set", "ftp_updated": "2026-12-10"}))
    assert y["value"] == "250 W" and "3.57 W/kg" in y["sub"] and "test would probably show more" in y["verdict"]


def test_form_bands():
    d = lambda ctl, atl: [{"day": TODAY, "ctl": ctl, "atl": atl}]
    assert K._load(ctx(daily=d(40, 68)))["status"] == "ok"
    assert K._load(ctx(daily=d(40, 75)))["status"] == "watch"
    assert K._load(ctx(daily=d(40, 38)))["status"] == "good"


def test_monotony_counts_rest_days():
    same = [ride(TODAY - timedelta(days=i)) for i in range(7)]          # the same load every day
    assert K._monotony_topic(ctx(same)) is None                          # no variation at all: undefined
    contrast = [ride(TODAY - timedelta(days=i), training_load=150 if i % 2 else 20) for i in range(7)]
    assert K._monotony_topic(ctx(contrast))["status"] == "good"


def test_polarisation_from_heart_rate_zones():
    y = K._polarisation(ctx([ride(TODAY)]))
    assert y["value"] == "93 / 4 / 3 %" and y["status"] == "good"
    grey = K._polarisation(ctx([ride(TODAY, hr_zones=[2000, 1000, 2000, 500, 0, 0, 0])]))
    assert grey["status"] == "watch"


def test_wbal_dip_as_share_of_w_prime():
    y = K._wbal(ctx([ride(TODAY - timedelta(days=3), wbal_depletion=16590)]))
    assert y["value"] == "79%" and y["status"] == "good" and "Endurance" in y["sub"]   # name cleaned


def test_fuel_per_hour_on_long_rides_only():
    y = K._fuel(ctx([ride(TODAY, carbs=420, moving_time_sec=10800), ride(TODAY, carbs=100, moving_time_sec=3600)]))
    assert y["value"] == "140 g/h"


def test_pro_numbers_of_a_ride(monkeypatch):
    row = {"type": "Ride", "moving_time_sec": 10800, "normalized_power_w": 197, "intensity_factor": 0.70,
           "variability_index": 1.03, "efficiency_factor": 1.5, "decoupling_pct": 6.1, "avg_cadence": 87,
           "avg_lr_balance": 50.0, "average_speed_mps": 9.5, "joules": 2068606, "wbal": 270, "carbs": 419,
           "gap": None, "stride": None, "hr_zones": [8953, 750, 580, 536, 0, 0, 0], "steady_decoupling_pct": None,
           "work_fade_pct": -0.2, "work_hr_drift_bpm": 0, "kj_before_work": 1488.7}
    monkeypatch.setattr(K, "query", lambda *a, **k: [row])
    monkeypatch.setattr(K, "_profile", lambda: {"w_prime_j": 21000})
    out = {n["label"]: n["value"] for n in K.for_activity("i1")}
    assert out["HR drift"] == "+6.1%" and out["Work"] == "2,069 kJ" and out["Carbs burned"] == "140 g/h"
    assert out["W' used"] == "1%" and out["Hard part after"] == "1,489 kJ" and out["Easy / mid / hard"] == "90/5/5%"


def test_pro_numbers_of_a_run(monkeypatch):
    row = {"type": "Run", "moving_time_sec": 3780, "normalized_power_w": None, "intensity_factor": None,
           "variability_index": None, "efficiency_factor": None, "decoupling_pct": None, "avg_cadence": 84.66,
           "avg_lr_balance": None, "average_speed_mps": 2.98, "joules": None, "wbal": None, "carbs": None,
           "gap": 2.97, "stride": 1.056, "hr_zones": [1043, 2691, 23, 0, 0, 0, 0], "steady_decoupling_pct": -0.8,
           "work_fade_pct": None, "work_hr_drift_bpm": None, "kj_before_work": None}
    monkeypatch.setattr(K, "query", lambda *a, **k: [row])
    out = {n["label"]: n["value"] for n in K.for_activity("i2")}
    assert out == {"HR drift": "-0.8%", "GAP": "5:37 /km", "Cadence": "169 spm", "Step": "1.06 m",
                   "Easy / mid / hard": "99/1/0%"}
