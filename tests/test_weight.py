"""core/weight.py: the last weigh-in is the weight; each weigh-in goes to Intervals.icu / Strava once."""
import os
from datetime import date

import pytest

from core import weight

ENV = {"INTERVALS_ATHLETE_ID": "i1", "INTERVALS_API_KEY": "k"}
TODAY = date(2026, 12, 4)


class FakeCursor:
    def __init__(self, row):
        self.row, self.sql = row, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchone(self):
        return self.row


@pytest.fixture
def sent(monkeypatch, tmp_path):
    monkeypatch.setattr(weight, "STATE_PATH", os.path.join(str(tmp_path), "weight_push.json"))
    calls = {"intervals": [], "strava": []}
    monkeypatch.setattr(weight, "_push_intervals", lambda env, day, kg: calls["intervals"].append((day, kg)))
    monkeypatch.setattr(weight, "_push_strava", lambda kg: calls["strava"].append(kg))
    return calls


def test_latest_reads_tuple_and_dict_rows():
    assert weight.latest(FakeCursor((date(2026, 11, 20), 80.123))) == (date(2026, 11, 20), 80.12)
    assert weight.latest(FakeCursor({"day": date(2026, 11, 20), "weight_kg": 80.1})) == (date(2026, 11, 20), 80.1)
    assert weight.latest(FakeCursor(None)) is None


def test_set_profile_writes_last_weighin():
    cur = FakeCursor((date(2026, 11, 20), 80.12))
    assert weight.set_profile(cur) == (date(2026, 11, 20), 80.12)
    assert "UPDATE athlete_profile" in cur.sql[-1][0] and cur.sql[-1][1] == (80.12, 80.12)
    cur = FakeCursor(None)
    assert weight.set_profile(cur) is None and len(cur.sql) == 1   # no weigh-in: profile left as is


def test_push_sends_each_weighin_once(sent):
    weighins = {date(2026, 10, 1): 81.0, date(2026, 11, 10): 79.4, date(2026, 11, 20): 80.12}
    out = weight.push(weighins, ENV, today=TODAY)
    assert sent["intervals"] == [(date(2026, 11, 10), 79.4), (date(2026, 11, 20), 80.12)]   # 10-01: too old
    assert sent["strava"] == [80.12]                                                         # the latest only
    assert len(out) == 3
    assert weight.push(weighins, ENV, today=TODAY) == []                                     # nothing new
    weighins[date(2026, 12, 4)] = 79.8
    weight.push(weighins, ENV, today=TODAY)
    assert sent["intervals"][-1] == (date(2026, 12, 4), 79.8) and sent["strava"][-1] == 79.8


def test_failed_send_is_retried(sent, monkeypatch):
    def boom(env, day, kg):
        raise RuntimeError("503")
    monkeypatch.setattr(weight, "_push_intervals", boom)
    out = weight.push({date(2026, 12, 4): 79.8}, ENV, today=TODAY)
    assert any("not sent" in line for line in out)
    monkeypatch.setattr(weight, "_push_intervals", lambda env, day, kg: sent["intervals"].append((day, kg)))
    weight.push({date(2026, 12, 4): 79.8}, ENV, today=TODAY)
    assert sent["intervals"] == [(date(2026, 12, 4), 79.8)]


def test_strava_without_scope_warns_once_per_weighin(sent, monkeypatch):
    def no_scope(kg):
        raise PermissionError("Strava token lacks profile:write")
    monkeypatch.setattr(weight, "_push_strava", no_scope)
    out = weight.push({date(2026, 12, 4): 79.8}, ENV, today=TODAY)
    assert any(line.startswith("Strava: not sent") for line in out)
    assert weight.push({date(2026, 12, 4): 79.8}, ENV, today=TODAY) == []
