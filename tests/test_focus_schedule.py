"""A scheduled focus change (core/focus.py): dual-sport until mid-January, bike priority after."""
from datetime import date

from core import focus

VALUE = {"mode": "dual", "since": "2026-10-07", "next": {"mode": "cycling", "from": "2027-01-18"}}


def test_focus_by_day():
    assert focus.focus_on(VALUE, date(2027, 1, 17)) == ("dual", "2026-10-07", VALUE["next"])
    assert focus.focus_on(VALUE, date(2027, 1, 18)) == ("cycling", "2027-01-18", None)
    assert focus.focus_on({"mode": "dual"}, date(2027, 6, 1))[0] == "dual"
    assert focus.focus_on({}, date(2027, 6, 1))[0] == focus.DEFAULT


def test_get_focus_names_the_change(monkeypatch):
    monkeypatch.setattr(focus, "_read", lambda: VALUE)
    f = focus.get_focus(date(2026, 12, 9))
    assert f["mode"] == "dual" and f["next"]["from"] == "2027-01-18"
    assert "from Mon 18 Jan 2027: cycling first" in f["short"]
    g = focus.get_focus(date(2027, 1, 25))
    assert g["mode"] == "cycling" and g["next"] is None and "one easy run per week" in g["running_rule"]


def test_the_switch_keeps_a_schedule_ahead(monkeypatch):
    stored = dict(VALUE)
    monkeypatch.setattr(focus, "_read", lambda: stored)
    monkeypatch.setattr(focus, "_write", lambda v: (stored.clear(), stored.update(v)))
    focus.set_focus("dual")
    assert stored["next"] == VALUE["next"] and stored["since"] == date.today().isoformat()
    focus.schedule_focus(None)
    assert "next" not in stored


def test_cycling_focus_has_two_gym_sessions():
    build = {"endurance": 2, "sst": 2, "vo2": 0, "run": 1, "weights": 4}
    assert focus.adjust_sessions(build, False, "cycling", "Build") == {**build, "weights": 2}
    taper = {"endurance": 2, "sst": 0, "vo2": 1, "run": 1, "weights": 1}
    assert focus.adjust_sessions(taper, False, "cycling", "Taper") == taper
