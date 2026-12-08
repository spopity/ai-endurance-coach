"""
Weather for training (2026-12-08): ride outside or on the trainer, when, and what to wear - and a
weekend long ride moves to the better day when one is clearly bad.

- forecast(): Open-Meteo hourly at home (HOME_LOCATION, as the race planner; geocoded once), 8 days,
  cached in state/training_weather.json for CACHE_MIN; a failed fetch waits RETRY_MIN and the last
  forecast is used for up to STALE_H. The KOM agent (/opt/kom) reads the same source per segment.
- outlook(day, sport, minutes): the best window of the day for the session (rides in daylight; runs
  06-21 h), what it brings, a verdict - outdoor / marginal / indoor - with its reasons, and the kit.
  Indoor for a ride: ice (at or below 1 C with rain or snow in the window or the 18 h before), snow,
  rain >= 1 mm in the window (or a 70%+ chance with some), gusts >= 55 or wind >= 35 km/h, feels-like
  <= -8 C, thunder, or no daylight window long enough. A run only goes indoor on ice, thunder or gusts
  >= 70 km/h. Marginal: a 40%+ chance of rain, gusts >= 40 km/h, feels-like <= -3 C (rides).
- The weather is shown next to the session (/week, the morning message, the dashboard), never written
  into the session itself: a new forecast doesn't change today's locked plan.
- The weekend long ride (core/schedule.build, `weekend_move`): when its day's forecast says indoor and
  the other weekend day's says outdoor, the two days swap - only if no hard days end up back to back
  and neither day is pinned or already locked. A move holds (state/weather_moves.json) until the new
  day turns indoor itself, so the plan doesn't flip with every forecast update.
"""
import json
import logging
import os
from datetime import date, datetime, timedelta

import requests

logger = logging.getLogger("AI_COACH_V1.training_weather")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "state", "training_weather.json")
MOVES = os.path.join(ROOT, "state", "weather_moves.json")
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CACHE_MIN, RETRY_MIN, STALE_H = 60, 15, 12
HORIZON_DAYS = 6          # weather decisions only this far ahead
HOURLY = ("temperature_2m,apparent_temperature,precipitation,precipitation_probability,snowfall,"
          "wind_speed_10m,wind_gusts_10m,wind_direction_10m,weather_code")
RUN_HOURS = (6, 21)
THUNDER = range(95, 100)

ICE_C, ICE_LOOKBACK_H = 1.0, 18   # wet roads from the evening before stay icy at or below 1 C
RIDE_RAIN_MM, RIDE_RAIN_PROB = 1.0, 70
RIDE_GUST, RIDE_WIND, RIDE_FEELS = 55, 35, -8
RUN_GUST = 70
MARGINAL_PROB, MARGINAL_GUST, MARGINAL_FEELS = 40, 40, -3


def _tz():
    from core.schedule import TZ
    return TZ


def _now() -> datetime:
    return datetime.now(_tz())


def _read(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _home() -> dict | None:
    from core.db import load_env
    from core.race_planner import DEFAULT_LOCATION
    from core.weather import geocode
    place = load_env().get("HOME_LOCATION") or DEFAULT_LOCATION
    cache = _read(CACHE)
    if cache.get("home", {}).get("place") == place:
        return cache["home"]
    g = geocode(place)
    return g and {"place": place, "lat": g["latitude"], "lon": g["longitude"]}


def forecast() -> dict | None:
    """{hours: {iso hour: {...}}, daily: {date: {sunrise, sunset}}, fetched} - cached, None without one."""
    cache = _read(CACHE)
    now = _now()
    fetched = datetime.fromisoformat(cache["fetched"]) if cache.get("fetched") else None
    failed = datetime.fromisoformat(cache["failed"]) if cache.get("failed") else None
    fresh = fetched and now - fetched < timedelta(minutes=CACHE_MIN)
    waiting = failed and now - failed < timedelta(minutes=RETRY_MIN)
    if fresh or waiting:
        return cache if fetched and now - fetched < timedelta(hours=STALE_H) else None
    try:
        home = _home()
        if not home:
            raise RuntimeError("home location not found")
        r = requests.get(FORECAST_URL, timeout=8, params={
            "latitude": home["lat"], "longitude": home["lon"], "hourly": HOURLY, "daily": "sunrise,sunset",
            "timezone": str(_tz()), "forecast_days": 8, "past_days": 1, "wind_speed_unit": "kmh"})
        r.raise_for_status()
        j = r.json()
        h = j["hourly"]
        keys = [k for k in h if k != "time"]
        hours = {t: {k: h[k][i] for k in keys} for i, t in enumerate(h["time"])}
        daily = {d: {"sunrise": j["daily"]["sunrise"][i], "sunset": j["daily"]["sunset"][i]}
                 for i, d in enumerate(j["daily"]["time"])}
        cache = {"home": home, "fetched": now.isoformat(timespec="minutes"), "hours": hours, "daily": daily}
        _write(CACHE, cache)
        return cache
    except Exception as e:
        logger.warning(f"Training weather unavailable: {e}")
        try:
            _write(CACHE, {**cache, "failed": now.isoformat(timespec="minutes")})
        except OSError:
            pass
        return cache if fetched and now - fetched < timedelta(hours=STALE_H) else None


# --- one session's outlook ---

COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def _compass(deg) -> str:
    return COMPASS[round((deg or 0) / 45) % 8]


def kit(sport: str, feels: float, rain: bool, windy: bool, dark: bool) -> str:
    """What to wear, by the coldest feels-like temperature of the window."""
    if sport == "ride":
        bands = [(20, "short kit"), (14, "short kit + arm warmers, gilet"),
                 (8, "long-sleeve jersey, knee warmers, light gloves"),
                 (3, "thermal jacket, tights, full gloves, overshoes"),
                 (-6, "winter jacket, thermal tights, winter gloves, overshoes, cap under the helmet"),
                 (-99, "full winter kit, lobster gloves, face cover")]
    else:
        bands = [(15, "shorts and a T-shirt"), (8, "long sleeve, shorts or light tights"),
                 (2, "tights, long sleeve + light jacket, light gloves"),
                 (-5, "thermal top, tights, gloves, hat"), (-99, "thermal layers, windproof jacket, gloves, hat, buff")]
    wear = next(text for limit, text in bands if feels >= limit)
    extra = [x for x, on in (("rain shell", rain), ("windproof layer", windy and sport == "run"),
                             ("lights", dark)) if on]
    return wear + (", " + ", ".join(extra) if extra else "")


def _window_hours(fc: dict, day: date, sport: str, minutes: int) -> list[list[str]]:
    """Candidate windows (lists of hourly keys) on `day` for a session of `minutes`."""
    n = max(1, -(-minutes // 60))
    if sport == "ride":
        sun = fc.get("daily", {}).get(day.isoformat())
        if not sun:
            return []
        rise = datetime.fromisoformat(sun["sunrise"])
        sset = datetime.fromisoformat(sun["sunset"])
        first, last = rise.hour + (1 if rise.minute > 0 else 0), sset.hour   # whole hours in daylight
    else:
        first, last = RUN_HOURS
    out = []
    for start in range(first, last - n + 1):
        keys = [f"{day.isoformat()}T{start + i:02d}:00" for i in range(n)]
        if all(k in fc["hours"] for k in keys):
            out.append(keys)
    return out


def _summary(fc: dict, keys: list[str]) -> dict:
    hs = [fc["hours"][k] for k in keys]
    first = datetime.fromisoformat(keys[0])
    before = [fc["hours"].get((first - timedelta(hours=i)).strftime("%Y-%m-%dT%H:00")) for i in range(1, ICE_LOOKBACK_H + 1)]
    wet_before = sum((h or {}).get("precipitation") or 0 for h in before)
    return {
        "from": keys[0][11:16], "to": f"{int(keys[-1][11:13]) + 1:02d}:00",
        "temp": round(sum(h["temperature_2m"] for h in hs) / len(hs), 1),
        "temp_min": min(h["temperature_2m"] for h in hs),
        "feels": min(h["apparent_temperature"] for h in hs),
        "wind": max(h["wind_speed_10m"] for h in hs), "gust": max(h["wind_gusts_10m"] for h in hs),
        "wind_from": _compass(hs[len(hs) // 2]["wind_direction_10m"]),
        "rain_mm": round(sum(h["precipitation"] or 0 for h in hs), 1),
        "rain_prob": max(h.get("precipitation_probability") or 0 for h in hs),
        "snow_cm": round(sum(h.get("snowfall") or 0 for h in hs), 1),
        "thunder": any((h.get("weather_code") or 0) in THUNDER for h in hs),
        "wet_before_mm": round(wet_before, 1),
    }


def _judge(s: dict, sport: str) -> tuple[str, list[str]]:
    reasons, marginal = [], []
    ice = s["temp_min"] <= ICE_C and (s["rain_mm"] > 0 or s["snow_cm"] > 0 or s["wet_before_mm"] >= 0.2)
    if ice:
        reasons.append(f"ice risk ({s['temp_min']:.0f} °C on wet roads)")
    if s["thunder"]:
        reasons.append("thunderstorms")
    if sport == "ride":
        if s["snow_cm"] > 0:
            reasons.append(f"snow ({s['snow_cm']} cm)")
        if s["rain_mm"] >= RIDE_RAIN_MM or (s["rain_prob"] >= RIDE_RAIN_PROB and s["rain_mm"] > 0.2):
            reasons.append(f"rain {s['rain_mm']} mm ({s['rain_prob']}%)")
        if s["gust"] >= RIDE_GUST or s["wind"] >= RIDE_WIND:
            reasons.append(f"wind {s['wind']:.0f} km/h, gusts {s['gust']:.0f}")
        if s["feels"] <= RIDE_FEELS:
            reasons.append(f"feels like {s['feels']:.0f} °C")
        if s["rain_prob"] >= MARGINAL_PROB:
            marginal.append(f"{s['rain_prob']}% chance of rain")
        if s["gust"] >= MARGINAL_GUST:
            marginal.append(f"gusts {s['gust']:.0f} km/h")
        if s["feels"] <= MARGINAL_FEELS:
            marginal.append(f"feels like {s['feels']:.0f} °C")
    elif s["gust"] >= RUN_GUST:
        reasons.append(f"gusts {s['gust']:.0f} km/h")
    if reasons:
        return "indoor", reasons
    return ("marginal", marginal) if marginal else ("outdoor", [])


def _penalty(s: dict, sport: str) -> float:
    verdict, _ = _judge(s, sport)
    return ({"outdoor": 0, "marginal": 50, "indoor": 200}[verdict] + s["rain_mm"] * 10 + s["rain_prob"] / 5
            + max(0, s["gust"] - 25) + max(0, 8 - s["feels"]) * 2)


def outlook(day: date, sport: str, minutes: int, fc: dict | None = None) -> dict | None:
    """The best window of `day` for an outdoor `sport` session of `minutes`: {from, to, temp, feels,
    wind, gust, wind_from, rain_mm, rain_prob, snow_cm, verdict, reasons, kit, text}; None without a
    forecast, beyond HORIZON_DAYS, or for gym."""
    if sport not in ("ride", "run"):
        return None
    today = _now().date()
    if not (today <= day <= today + timedelta(days=HORIZON_DAYS)):
        return None
    fc = fc if fc is not None else forecast()
    if not fc or not fc.get("hours"):
        return None
    now_key = _now().strftime("%Y-%m-%dT%H:00")
    windows = [w for w in _window_hours(fc, day, sport, minutes) if day > today or w[0] >= now_key]
    if not windows:
        if sport == "ride" and _window_hours(fc, day, sport, 60):
            return {"verdict": "indoor", "reasons": [f"no {minutes} min of daylight left"], "kit": None,
                    "text": f"🌙 Not enough daylight for {minutes} min outside → trainer"}
        return None
    s = min((_summary(fc, w) for w in windows), key=lambda s: _penalty(s, sport))
    verdict, reasons = _judge(s, sport)
    dark = sport == "run" and (int(s["from"][:2]) < 8 or int(s["to"][:2]) > 16)
    s.update(verdict=verdict, reasons=reasons,
             kit=kit(sport, s["feels"], s["rain_prob"] >= MARGINAL_PROB or s["rain_mm"] > 0, s["gust"] >= 35, dark))
    cond = (f"{s['temp']:.0f} °C (feels {s['feels']:.0f}), wind {s['wind']:.0f} km/h {s['wind_from']}"
            + (f" (gusts {s['gust']:.0f})" if s["gust"] - s["wind"] >= 10 else "")
            + (f", rain {s['rain_mm']} mm" if s["rain_mm"] else f", {s['rain_prob']}% rain" if s["rain_prob"] >= 20 else ", dry"))
    icon = {"outdoor": "🌤", "marginal": "🌥", "indoor": "🌧"}[verdict]
    if verdict == "indoor":
        where = ("trainer" if sport == "ride" else "treadmill, or very carefully") + ": " + "; ".join(reasons)
    else:
        where = f"outside {s['from']}–{s['to']}" + (f" ({'; '.join(reasons)})" if reasons else "") + f" · wear: {s['kit']}"
    s["text"] = f"{icon} {cond} → {where}"
    return s


# --- the weekend long ride ---

def _moves() -> dict:
    return _read(MOVES)


def save_move(src: str, dst: str, why: str):
    data = {k: v for k, v in _moves().items() if k >= (_now().date() - timedelta(days=7)).isoformat()}
    data[src] = {"to": dst, "why": why, "at": _now().isoformat(timespec="minutes")}
    try:
        _write(MOVES, data)
    except OSError as e:
        logger.warning(f"Weather move not kept: {e}")


def weekend_move(sat: date, sun: date, long_on: date, minutes: int, fc: dict | None = None) -> dict | None:
    """Should the long ride on `long_on` (Sat or Sun) move to the other weekend day?
    {to, why, kept} or None. A move made earlier holds until its new day turns indoor."""
    other = sun if long_on == sat else sat
    fc = fc if fc is not None else forecast()
    here, there = outlook(long_on, "ride", minutes, fc), outlook(other, "ride", minutes, fc)
    if not here or not there:
        return None
    prev = _moves().get(long_on.isoformat())
    if prev and prev.get("to") == other.isoformat() and there["verdict"] != "indoor":
        return {"to": other, "why": prev["why"], "kept": True}
    if here["verdict"] == "indoor" and there["verdict"] == "outdoor":
        why = (f"moved from {long_on:%A}: {'; '.join(here['reasons'])} - {other:%A} looks good "
               f"({there['temp']:.0f} °C, {'dry' if not there['rain_mm'] else str(there['rain_mm']) + ' mm'})")
        return {"to": other, "why": why, "kept": False}
    return None
