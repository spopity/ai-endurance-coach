"""Indoor riding helpers (core/indoor.py): the FTP reminder and duplicate recordings."""
from datetime import datetime, timedelta, timezone

import pytest

from core import indoor

T0 = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)


def act(i, kind, dev, start_min=0, mins=60, power=True, hr=True, load=50):
    return {"id": i, "external_id": f"i{i}", "name": "FTP test", "type": kind, "device_name": dev,
            "start_time": T0 + timedelta(minutes=start_min), "elapsed_time_sec": mins * 60,
            "avg_power_w": 200 if power else None, "avg_hr": 140 if hr else None, "training_load": load}


def test_the_edge_copy_is_kept_over_the_app():
    pairs = indoor.overlapping([act(1, "VirtualRide", "MyWhoosh"), act(2, "Ride", "Garmin Edge 830", 1, 62)])
    assert [(k["id"], d["id"]) for k, d in pairs] == [(2, 1)]


def test_power_first_then_length():
    pairs = indoor.overlapping([act(1, "VirtualRide", "PEAKSWARE TrainingPeaks Virtual"),
                                act(2, "Ride", "Garmin Edge 830", 0, 60, power=False)])
    assert pairs[0][0]["id"] == 1, "the recording without power is the copy"


def test_not_duplicates():
    assert indoor.overlapping([act(1, "GravelRide", "Garmin Edge 830"), act(2, "WeightTraining", "Garmin fenix 6")]) == []
    assert indoor.overlapping([act(1, "Ride", "Edge", 0, 60), act(2, "Ride", "Edge", 50, 60)]) == [], "10 min shared"
    assert indoor.overlapping([act(1, "Run", "fenix"), act(2, "Ride", "Edge")]) == [], "a brick isn't a duplicate"


@pytest.fixture
def store(tmp_path, monkeypatch):
    from core import overview, strava_notes
    db = {"rows": [act(1, "VirtualRide", "MyWhoosh"), act(2, "Ride", "Garmin Edge 830", 1, 62)], "sql": []}
    monkeypatch.setattr(indoor, "DUPES", str(tmp_path / "d.json"))
    monkeypatch.setattr(overview, "query", lambda sql, params=(): db["rows"])
    monkeypatch.setattr(strava_notes, "_execute", lambda sql, params=(): db["sql"].append((sql.split()[0], params)))
    return db


def test_marked_once_and_asked_once(store):
    new = indoor.check_duplicates(T0 + timedelta(hours=3))
    assert [(e["keep"], e["drop"]) for e in new] == [(2, 1)] and store["sql"] == [("UPDATE", (2, 1))]
    assert indoor.check_duplicates(T0 + timedelta(hours=4)) == [], "known pairs aren't marked again"
    assert [e["drop"] for e in indoor.unsent()] == [1]
    indoor.mark_sent(1)
    assert indoor.unsent() == []
    assert "recorded twice" in indoor.message(new[0]) and "MyWhoosh" in indoor.message(new[0])


def test_keep_both(store):
    indoor.check_duplicates(T0 + timedelta(hours=3))
    assert "Kept both" in indoor.resolve(1, "keep")
    assert store["sql"][-1] == ("UPDATE", (1,))
    assert indoor.check_duplicates(T0 + timedelta(hours=4)) == [], "a 'keep both' is never asked again"


def test_ftp_watch(tmp_path, monkeypatch):
    from core import overview
    ftp = {"v": 250}
    monkeypatch.setattr(indoor, "FTP_STATE", str(tmp_path / "f.json"))
    monkeypatch.setattr(overview, "query", lambda sql, params=(): [{"ftp": ftp["v"]}])
    sent = []
    assert indoor.ftp_watch(sent.append) is None and sent == [], "the first run is the baseline"
    assert indoor.ftp_watch(sent.append) is None
    ftp["v"] = 262
    assert "now 262 W (was 250 W)" in indoor.ftp_watch(sent.append) and len(sent) == 1
    assert indoor.ftp_watch(sent.append) is None, "told once"
