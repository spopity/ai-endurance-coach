"""Automation deletes only the coach's own planned workouts that weren't done - never an activity (an extra,
unplanned gym session stays), never the athlete's own calendar entries, never a workout paired with an activity."""
import os
import re

import pytest

from core import workouts as W

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.text = status, body or {}, ""

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def _fake(monkeypatch, event, listed_pair=None, db_pair=None):
    """GET /events/{id} returns `event` (never the pairing, like Intervals.icu); the day's list carries
    `listed_pair`; our activities table `db_pair`."""
    import core.overview as O
    calls = []

    def api(method, path, **kw):
        calls.append((method, path))
        if method == "GET" and path == "/events":
            return _Resp(200, [{"id": event["id"], "paired_activity_id": listed_pair}])
        if method == "GET":
            return _Resp(404) if event is None else _Resp(200, event)
        return _Resp(200)
    monkeypatch.setattr(W, "_api", api)
    monkeypatch.setattr(O, "query", lambda sql, p=(): [{"external_id": db_pair}] if db_pair else [])
    return calls


def test_own_unpaired_planned_workout_is_deleted(monkeypatch):
    calls = _fake(monkeypatch, {"id": 7, "category": "WORKOUT", "external_id": "aicoach-2026-12-21-gym"})
    W.delete_planned_event(7)
    assert ("DELETE", "/events/7") in calls


@pytest.mark.parametrize("listed, db", [("i99", None), (None, "i99")])
def test_done_workout_kept_when_only_the_list_or_db_knows_the_pairing(monkeypatch, listed, db):
    calls = _fake(monkeypatch, {"id": 7, "category": "WORKOUT", "external_id": "aicoach-2026-12-19-long_ride",
                                "start_date_local": "2026-12-19T00:00:00"}, listed_pair=listed, db_pair=db)
    with pytest.raises(W.NotRemovable):
        W.delete_planned_event(7)
    assert not any(m == "DELETE" for m, _ in calls)


def test_pairing_lookup_failing_means_keep(monkeypatch):
    import core.overview as O
    calls = _fake(monkeypatch, {"id": 7, "category": "WORKOUT", "external_id": "aicoach-2026-12-21-gym"})
    monkeypatch.setattr(O, "query", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(W.NotRemovable):
        W.delete_planned_event(7)
    assert not any(m == "DELETE" for m, _ in calls)


@pytest.mark.parametrize("event", [
    {"id": 7, "category": "WORKOUT", "external_id": "aicoach-2026-12-21-gym", "paired_activity_id": "i99"},  # done
    {"id": 7, "category": "WORKOUT", "external_id": None, "name": "My own gym session"},   # added by the athlete
    {"id": 7, "category": "NOTE", "external_id": "aicoach-2026-12-21-x"},                 # not a workout
    {"id": 7, "category": "RACE_A", "external_id": "something-else"},
])
def test_everything_else_is_left_alone(monkeypatch, event):
    calls = _fake(monkeypatch, event)
    with pytest.raises(W.NotRemovable):
        W.delete_planned_event(7)
    assert not any(m == "DELETE" for m, _ in calls)


def test_already_gone_is_fine(monkeypatch):
    calls = _fake(monkeypatch, None)
    W.delete_planned_event(7)
    assert not any(m == "DELETE" for m, _ in calls)


def test_no_other_code_deletes_on_intervals():
    """Only two deletes exist: the guarded planned-workout delete, and the duplicate copy the athlete taps
    'Delete the copy' for (core/indoor.py). A new one must go through delete_planned_event."""
    found = []
    for base in ("core", "ingest", "scripts", "agents"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
            for f in files:
                if f.endswith(".py"):
                    text = open(os.path.join(dirpath, f)).read()
                    if re.search(r'"DELETE"|requests\.delete\(|method="DELETE"', text):
                        found.append(os.path.relpath(os.path.join(dirpath, f), ROOT))
    for f in ("telegram_bot.py", "app.py"):
        if re.search(r'"DELETE"|requests\.delete\(', open(os.path.join(ROOT, f)).read()):
            found.append(f)
    assert sorted(found) == ["core/indoor.py", "core/workouts.py"]
    text = open(os.path.join(ROOT, "core", "workouts.py")).read()
    assert text.count('"DELETE"') == 1
