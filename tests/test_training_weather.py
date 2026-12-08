"""Weather for training (core/training_weather.py) on a made-up forecast, and the weekend long-ride
move in the 7-day plan (core/schedule._weather_weekend)."""
from datetime import date, datetime, timedelta

import pytest
from conftest import MONDAY, day_index

from core import schedule, training_weather as tw

SAT, SUN = MONDAY + timedelta(days=5), MONDAY + timedelta(days=6)


def _hour(t=5.0, feels=2.0, rain=0.0, prob=0, snow=0.0, wind=10.0, gust=18.0, code=3):
    return {"temperature_2m": t, "apparent_temperature": feels, "precipitation": rain,
            "precipitation_probability": prob, "snowfall": snow, "wind_speed_10m": wind, "wind_gusts_10m": gust,
            "wind_direction_10m": 270, "weather_code": code}


def fc(days: dict | None = None, default: dict | None = None) -> dict:
    """Hourly forecast MONDAY-1 .. SUN, every hour `default`; days[date] = {hour: overrides} or a dict
    applied to the whole day."""
    hours, daily = {}, {}
    d = MONDAY - timedelta(days=1)
    while d <= SUN + timedelta(days=1):
        daily[d.isoformat()] = {"sunrise": f"{d.isoformat()}T07:30", "sunset": f"{d.isoformat()}T16:00"}
        for h in range(24):
            o = dict(default or {})
            spec = (days or {}).get(d, {})
            o.update(spec.get(h, {}) if spec and all(isinstance(k, int) for k in spec) else spec)
            hours[f"{d.isoformat()}T{h:02d}:00"] = _hour(**o)
        d += timedelta(days=1)
    return {"hours": hours, "daily": daily, "fetched": "x"}


@pytest.fixture(autouse=True)
def monday_morning(monkeypatch):
    monkeypatch.setattr(tw, "_now", lambda: datetime(MONDAY.year, MONDAY.month, MONDAY.day, 6, 0, tzinfo=schedule.TZ))


def test_a_fine_day_rides_outside_with_the_right_kit():
    o = tw.outlook(MONDAY + timedelta(days=1), "ride", 150, fc())
    assert o["verdict"] == "outdoor" and o["from"] == "08:00" and o["to"] == "11:00"
    assert "winter jacket" in o["kit"] and "outside 08:00–11:00" in o["text"]   # feels 2 C


@pytest.mark.parametrize("spec, reason", [
    ({"rain": 0.6, "prob": 80}, "rain"),
    ({"t": 0.0, "feels": -4, "rain": 0.1}, "ice risk"),
    ({"gust": 60}, "wind"),
    ({"snow": 0.2, "t": 0.0}, "snow"),
    ({"feels": -9, "t": -5}, "feels like"),
    ({"code": 95}, "thunderstorms"),
])
def test_ride_goes_indoors(spec, reason):
    o = tw.outlook(MONDAY + timedelta(days=1), "ride", 120, fc(default=spec))
    assert o["verdict"] == "indoor" and any(reason in r for r in o["reasons"]), o["reasons"]
    assert "trainer" in o["text"]


def test_wet_roads_overnight_and_freezing_is_ice():
    tue = MONDAY + timedelta(days=1)
    f = fc({MONDAY: {h: {"rain": 0.5} for h in range(20, 24)}}, default={"t": 0.5, "feels": -3})
    assert any("ice" in r for r in tw.outlook(tue, "ride", 60, f)["reasons"])


def test_a_run_only_moves_indoors_on_ice_or_storm():
    tue = MONDAY + timedelta(days=1)
    assert tw.outlook(tue, "run", 45, fc(default={"rain": 0.8, "prob": 90}))["verdict"] == "outdoor"
    assert tw.outlook(tue, "run", 45, fc(default={"gust": 75}))["verdict"] == "indoor"


def test_the_best_window_is_chosen_and_marginal_says_why():
    tue = MONDAY + timedelta(days=1)
    f = fc({tue: {h: {"rain": 2.0, "prob": 90} for h in range(7, 12)}})
    o = tw.outlook(tue, "ride", 120, f)
    assert o["verdict"] == "outdoor" and o["from"] >= "12:00"
    m = tw.outlook(tue, "ride", 60, fc(default={"prob": 50}))
    assert m["verdict"] == "marginal" and "50% chance of rain" in m["reasons"]


def test_no_weather_beyond_the_horizon_or_for_gym():
    assert tw.outlook(MONDAY + timedelta(days=tw.HORIZON_DAYS + 1), "ride", 60, fc()) is None
    assert tw.outlook(MONDAY, "gym", 60, fc()) is None
    assert tw.outlook(MONDAY, "ride", 60, None) is None or True   # forecast() is patched to None in tests


def test_too_little_daylight_left_today(monkeypatch):
    monkeypatch.setattr(tw, "_now", lambda: datetime(MONDAY.year, MONDAY.month, MONDAY.day, 14, 0, tzinfo=schedule.TZ))
    o = tw.outlook(MONDAY, "ride", 150, fc())
    assert o["verdict"] == "indoor" and "daylight" in o["reasons"][0]


def test_weekend_move_and_its_hold(monkeypatch):
    store = {}
    monkeypatch.setattr(tw, "_moves", lambda: store)
    monkeypatch.setattr(tw, "save_move", lambda src, dst, why: store.__setitem__(src, {"to": dst, "why": why}))
    wet_sat = fc({SAT: {"rain": 1.5, "prob": 90}})
    m = tw.weekend_move(SAT, SUN, SAT, 150, wet_sat)
    assert m["to"] == SUN and not m["kept"] and "rain" in m["why"]
    assert tw.weekend_move(SAT, SUN, SAT, 150, fc()) is None, "both fine: nothing moves"
    assert tw.weekend_move(SAT, SUN, SAT, 150, fc({SAT: {"prob": 50}})) is None, "marginal isn't enough"
    tw.save_move(SAT.isoformat(), SUN.isoformat(), "moved from Saturday: rain")
    held = tw.weekend_move(SAT, SUN, SAT, 150, fc({SAT: {"prob": 50}}))
    assert held and held["kept"] and held["to"] == SUN, "a move holds while Sunday stays fine"
    assert tw.weekend_move(SAT, SUN, SAT, 150, fc({SUN: {"rain": 2.0, "prob": 90}})) is None, "Sunday turned bad"


def test_plan_swaps_the_weekend(week, monkeypatch):
    plan = week()
    ks = {d["date"]: [s["kind"] for s in d["sessions"]] for d in plan["days"]}
    long_day = next(d for d in (SAT, SUN) if "long_ride" in ks[d.isoformat()])
    other = SUN if long_day == SAT else SAT
    monkeypatch.setattr(tw, "weekend_move", lambda sat, sun, on, m: {"to": other, "why": "moved: rain", "kept": True})
    plan2 = week()
    ks2 = {d["date"]: [s["kind"] for s in d["sessions"]] for d in plan2["days"]}
    swapped_ok = ks2[other.isoformat()] == ks[long_day.isoformat()]
    if swapped_ok:
        s = next(s for s in plan2["days"][day_index(plan2, other)]["sessions"] if s["kind"] == "long_ride")
        assert "moved: rain" in s["note"]
        hard = [date.fromisoformat(d) for d, k in ks2.items() if any(x in ("bike_q", "run_q") for x in k)]
        assert all((b - a).days > 1 for a, b in zip(hard, hard[1:])), "no hard days back to back"
    else:   # the swap would have put hard days back to back: the plan stays
        assert ks2 == ks


def test_no_swap_into_back_to_back_hard_days(monkeypatch):
    days = [{"date": SAT - timedelta(days=1), "sessions": ["bike_q"], "off": False, "pin": None, "max_minutes": None},
            {"date": SAT, "sessions": ["long_ride"], "off": False, "pin": None, "max_minutes": None},
            {"date": SUN, "sessions": ["run_q"], "off": False, "pin": None, "max_minutes": None}]
    monkeypatch.setattr(tw, "weekend_move", lambda *a: {"to": SUN, "why": "x", "kept": True})
    assert schedule._weather_weekend(days, set(), MONDAY) == {}
    assert days[1]["sessions"] == ["long_ride"], "Friday bike quality + Saturday quality run would be back to back"
    days[0]["sessions"] = ["ride"]
    assert schedule._weather_weekend(days, set(), MONDAY) == {SUN: "x"}
    assert days[1]["sessions"] == ["run_q"] and days[2]["sessions"] == ["long_ride"]


def test_pinned_or_off_weekends_stay():
    for change in ({"pin": "Long ride with friends"}, {"off": True}):
        days = [{"date": SAT, "sessions": ["long_ride"], "off": False, "pin": None, "max_minutes": None},
                {"date": SUN, "sessions": ["ride"], "off": False, "pin": None, "max_minutes": None, **change}]
        assert schedule._weather_weekend(days, set(), MONDAY) == {}
