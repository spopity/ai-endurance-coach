"""Gear from Strava (core/gear.py): levels, the alerts sent once per level, the text."""
from core import gear


def test_levels():
    assert gear.level(599, gear.SHOE_KM) == "ok"
    assert gear.level(600, gear.SHOE_KM) == "due" and gear.level(799, gear.SHOE_KM) == "due"
    assert gear.level(800, gear.SHOE_KM) == "over"
    assert gear.level(2499, gear.CHAIN_KM) == "ok" and gear.level(2500, gear.CHAIN_KM) == "due"
    assert gear.level(3000, gear.CHAIN_KM) == "over"


def test_indoor():
    assert gear._indoor({"sport_type": "VirtualRide"}) and gear._indoor({"sport_type": "Ride", "trainer": True})
    assert not gear._indoor({"sport_type": "GravelRide", "trainer": False})


def _items(shoe_km=718, chain_lv="ok", since="2026-12-08"):
    return [{"id": "g1", "name": "HOKA Bondi 9", "kind": "shoe", "total_km": shoe_km,
             "items": [{"part": "shoes", "km": shoe_km, "since": None, "level": gear.level(shoe_km, gear.SHOE_KM),
                        "text": f"{shoe_km} km"}]},
            {"id": "b1", "name": "Addict Grvl", "kind": "bike", "total_km": 1466,
             "items": [{"part": "chain", "km": 2600, "since": since, "level": chain_lv, "text": "2600 km"},
                       {"part": "tyres", "km": 100, "since": since, "level": "ok", "text": "100 km outdoors"}]}]


def test_alerts_once_per_level(tmp_path, monkeypatch):
    monkeypatch.setattr(gear, "ALERTS", str(tmp_path / "a.json"))
    assert gear.due(_items()) == ["👟 HOKA Bondi 9 - 718 km"]
    assert gear.due(_items()) == [], "told once"
    assert gear.due(_items(shoe_km=805)) == ["👟 HOKA Bondi 9 - 805 km"], "the next level is told again"
    assert gear.due(_items(shoe_km=810, chain_lv="due")) == ["🚲 Addict Grvl - chain: 2600 km"]
    assert gear.due(_items(shoe_km=810, chain_lv="due", since="2027-03-01")) == ["🚲 Addict Grvl - chain: 2600 km"], \
        "after a new record the count (and its alerts) start again"


def test_dry_run_marks_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(gear, "ALERTS", str(tmp_path / "a.json"))
    assert gear.due(_items(), mark=False) and gear.due(_items(), mark=False)


def test_text():
    t = gear.text(_items(chain_lv="due"))
    assert "👟 **HOKA Bondi 9** - 718 km in all" in t and "🟠 718 km" in t
    assert "🟠 🔗 Chain: 2600 km" in t and "✅ 🛞 Tyres: 100 km outdoors" in t
    assert gear.text([]) == "No gear in use on Strava yet."


def test_link_and_unlink(tmp_path, monkeypatch):
    monkeypatch.setattr(gear, "SETTINGS", str(tmp_path / "g.json"))
    gear.link("b2", "b1")
    assert gear.aliases() == {"b2": "b1"}
    gear.link("b2", None)
    assert gear.aliases() == {}


def test_count_starts_when_recorded():
    from datetime import date, datetime, timezone
    made = datetime(2026, 12, 8, 21, 40, tzinfo=timezone.utc)
    assert gear._start({"day": date(2026, 12, 8), "created_at": made}) == made, "today's earlier rides were on the old chain"
    start = gear._start({"day": date(2026, 10, 1), "created_at": made})
    assert start.date() == date(2026, 10, 1) and start.hour == 0
    assert gear._start(None).date() == gear.TRACKED_FROM
