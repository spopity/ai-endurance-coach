"""Quiet hours (core/notify.py): nothing is sent at night; it goes out as one message in the morning."""
from datetime import datetime

from core import notify


def test_held_at_night_sent_in_the_morning(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "HELD", str(tmp_path / "held.jsonl"))
    monkeypatch.setattr(notify, "_send", lambda env, text, source: sent.append((text, source)))
    night = datetime(2026, 12, 9, 4, 30, tzinfo=notify.TZ)
    monkeypatch.setattr(notify, "quiet", lambda now=None: (now or night).hour < 7 or (now or night).hour >= 22)
    notify.notify_telegram({}, "Gear check", source="gear")
    notify.notify_telegram({}, "Strava names", source="sync_strava_names")
    assert sent == [] and notify.flush_held({}, night) == 0
    morning = datetime(2026, 12, 9, 7, 10, tzinfo=notify.TZ)
    assert notify.flush_held({}, morning) == 2
    assert sent[0][0].startswith("🌙 Overnight") and "Gear check" in sent[0][0] and "Strava names" in sent[0][0]
    assert sent[0][1] == "gear+sync_strava_names"
    assert notify.flush_held({}, morning) == 0, "sent once"


def test_quiet_hours():
    assert notify.quiet(datetime(2026, 12, 9, 22, 0, tzinfo=notify.TZ))
    assert notify.quiet(datetime(2026, 12, 9, 6, 59, tzinfo=notify.TZ))
    assert not notify.quiet(datetime(2026, 12, 9, 7, 0, tzinfo=notify.TZ))
    assert not notify.quiet(datetime(2026, 12, 9, 21, 59, tzinfo=notify.TZ))
