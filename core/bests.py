"""
Personal records for the dashboard: peak power on the bike and the fastest 5k / 10k / half /
marathon running, over a chosen window (7 days, a month, 6 or 12 months, all time).

The per-activity best efforts come from Intervals.icu (activity-power-curves and
activity-pace-curves, which find the best stretch inside each activity, like Strava's best
efforts) and are kept in activity_bests: sync() after every sync for the last days, and once for
the whole history (scripts/backfill_bests.py). records() reads only the database.
"""
import logging
from datetime import date, timedelta

import requests

from core.db import get_connection, load_env
from core.overview import query
from core.plan import RIDE_TYPES, RUN_TYPES

logger = logging.getLogger("AI_COACH_V1.bests")

API = "https://intervals.icu/api/v1"
# The durations TrainingPeaks / Intervals.icu / Strava put first: sprint, anaerobic, VO2max,
# threshold, hour.
POWER_SECS = {5: "5 s", 60: "1 min", 300: "5 min", 1200: "20 min", 3600: "1 h"}
RUN_METRES = {5000: "5k", 10000: "10k", 21097.5: "Half", 42195: "Marathon"}
# Stored besides, for the coach (best_efforts tool) - the dashboard card shows the ones above.
EXTRA_POWER_SECS = {15: "15 s", 30: "30 s", 180: "3 min", 480: "8 min", 600: "10 min", 1800: "30 min", 7200: "2 h"}
EXTRA_RUN_METRES = {400: "400 m", 1000: "1 km", 1609.34: "Mile", 3000: "3k", 15000: "15k", 30000: "30k"}
ALL_POWER_SECS = {**POWER_SECS, **EXTRA_POWER_SECS}
ALL_RUN_METRES = {**RUN_METRES, **EXTRA_RUN_METRES}
RANGES = {"7d": "7 days", "1m": "1 month", "6m": "6 months", "12m": "12 months", "all": None}
MAX_WATTS = 2500           # above this a power value is a spike, not an effort
MAX_RUN_SPEED = 6.3        # m/s, about world-record 5k pace - faster is a GPS glitch
# A "run" with a vehicle's top speed AND a fast average over the whole activity was a ride or a
# skate saved as a run (a 40 km "Track" at up to 69 km/h). GPS spikes alone are common on real runs.
NOT_A_RUN_MAX_SPEED = 15   # m/s, 54 km/h
NOT_A_RUN_AVG_SPEED = 4    # m/s over the whole activity
CHUNK_DAYS = 366           # the backfill asks Intervals.icu for one year at a time


def _get(path: str, params: dict) -> dict:
    env = load_env()
    r = requests.get(f"{API}/athlete/{env['INTERVALS_ATHLETE_ID']}{path}", params=params,
                     auth=("API_KEY", env["INTERVALS_API_KEY"]), timeout=180)
    r.raise_for_status()
    return r.json()


def parse_power(payload: dict) -> list[tuple[str, float, float]]:
    """[(external_id, secs, watts)] from activity-power-curves (a curve stops at the ride's length)."""
    secs = payload.get("secs") or []
    out = []
    for c in payload.get("curves") or []:
        for s, w in zip(secs, c.get("watts") or []):
            if s in ALL_POWER_SECS and w and 0 < w <= MAX_WATTS:
                out.append((c["id"], float(s), float(w)))
    return out


def parse_runs(payload: dict) -> list[tuple[str, float, float]]:
    """[(external_id, metres, seconds)] from activity-pace-curves (a curve stops at the run's length)."""
    dists = payload.get("distances") or []
    out = []
    for c in payload.get("curves") or []:
        for d, t in zip(dists, c.get("secs") or []):
            key = next((k for k in ALL_RUN_METRES if abs(k - d) < 1), None)
            if key and t and d / t <= MAX_RUN_SPEED:
                out.append((c["id"], float(key), float(t)))
    return out


def fetch(oldest: date, newest: date) -> list[tuple[str, str, float, float]]:
    """Best efforts of every ride and run between the two days: [(external_id, sport, key, value)]."""
    span = {"oldest": oldest.isoformat(), "newest": newest.isoformat()}
    power = _get("/activity-power-curves.json", {**span, "type": "Ride", "secs": ",".join(map(str, sorted(ALL_POWER_SECS)))})
    runs = _get("/activity-pace-curves.json", {**span, "type": "Run",
                                               "distances": ",".join(map(str, sorted(ALL_RUN_METRES)))})
    return ([(i, "ride", k, v) for i, k, v in parse_power(power)]
            + [(i, "run", k, v) for i, k, v in parse_runs(runs)])


def store(rows: list[tuple[str, str, float, float]], ids: set[str] | None = None):
    """Replaces the stored bests of the activities in `rows` (and of `ids`, which may have lost theirs)."""
    ids = (ids or set()) | {r[0] for r in rows}
    if not ids:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM activity_bests WHERE external_id = ANY(%s);", (list(ids),))
            cur.executemany("INSERT INTO activity_bests (external_id, sport, key, value) VALUES (%s, %s, %s, %s);",
                            rows)
        conn.commit()
    finally:
        conn.close()


def sync(days: int, today: date | None = None) -> int:
    """Refreshes the best efforts of the last `days` (after every sync). Returns the rows stored."""
    today = today or date.today()
    rows = fetch(today - timedelta(days=days), today + timedelta(days=1))
    store(rows)
    return len(rows)


def backfill(since: date, today: date | None = None) -> int:
    """The whole history, a year at a time (scripts/backfill_bests.py)."""
    today = today or date.today()
    total, start = 0, since
    while start <= today:
        end = min(start + timedelta(days=CHUNK_DAYS - 1), today + timedelta(days=1))
        rows = fetch(start, end)
        store(rows)
        logger.info(f"Bests {start} - {end}: {len(rows)} values")
        total += len(rows)
        start = end + timedelta(days=1)
    return total


def _link(r: dict) -> str:
    return (f"https://www.strava.com/activities/{r['strava_id']}" if r.get("strava_id")
            else f"https://intervals.icu/activities/{r['external_id']}")


def _best(sport: str, since_interval: str | None) -> dict[float, dict]:
    """{key: the best effort and its activity} - the first activity to reach it wins a tie."""
    order = "value DESC" if sport == "ride" else "value ASC"
    types = list(RIDE_TYPES if sport == "ride" else RUN_TYPES)
    rows = query(f"""
        SELECT DISTINCT ON (b.key) b.key, b.value, a.external_id, a.strava_id, a.name, a.type, a.start_time
        FROM activity_bests b JOIN activities a ON a.external_id = b.external_id AND a.superseded_by IS NULL
        WHERE b.sport = %s AND a.type = ANY(%s)
          AND NOT (b.sport = 'run' AND COALESCE((a.raw_payload->>'max_speed')::float, 0) > {NOT_A_RUN_MAX_SPEED}
                   AND a.distance_m / NULLIF(a.moving_time_sec, 0) >= {NOT_A_RUN_AVG_SPEED})
          {"AND a.start_time >= now() - %s::interval" if since_interval else ""}
        ORDER BY b.key, {order}, a.start_time;
    """, (sport, types, since_interval) if since_interval else (sport, types))
    return {r["key"]: r for r in rows}


def _since(range_key: str | None) -> str | None:
    if range_key and range_key not in RANGES:
        raise ValueError(f"Unknown range {range_key!r}")
    return RANGES.get(range_key or "all")


def best_efforts(sport: str, range_key: str = "all", top: int = 3) -> list[dict]:
    """For the coach: per duration (ride, watts) or distance (run, time) the `top` best efforts in the
    window, each with its activity and date."""
    if sport not in ("ride", "run"):
        raise ValueError("sport must be ride or run")
    labels = ALL_POWER_SECS if sport == "ride" else ALL_RUN_METRES
    since = _since(range_key)
    order = "b.value DESC" if sport == "ride" else "b.value ASC"
    types = list(RIDE_TYPES if sport == "ride" else RUN_TYPES)
    rows = query(f"""
        SELECT * FROM (
            SELECT b.key, b.value, a.external_id, a.name, a.planned_name, a.start_time,
                   row_number() OVER (PARTITION BY b.key ORDER BY {order}, a.start_time) AS rank
            FROM activity_bests b JOIN activities a ON a.external_id = b.external_id AND a.superseded_by IS NULL
            WHERE b.sport = %s AND a.type = ANY(%s)
              AND NOT (b.sport = 'run' AND COALESCE((a.raw_payload->>'max_speed')::float, 0) > {NOT_A_RUN_MAX_SPEED}
                       AND a.distance_m / NULLIF(a.moving_time_sec, 0) >= {NOT_A_RUN_AVG_SPEED})
              {"AND a.start_time >= now() - %s::interval" if since else ""}
        ) x WHERE rank <= %s ORDER BY key, rank;
    """, (sport, types, since, top) if since else (sport, types, top))
    out = []
    for r in rows:
        label = next((v for k, v in labels.items() if abs(k - r["key"]) < 1), f"{r['key']:g}")
        item = {"effort": label, "rank": r["rank"], "date": r["start_time"].date().isoformat(),
                "activity": r["planned_name"] or r["name"], "external_id": r["external_id"]}
        if sport == "ride":
            item["watts"] = round(r["value"])
        else:
            sec = r["value"]
            item["time"] = f"{int(sec // 3600)}:{int(sec % 3600 // 60):02d}:{int(sec % 60):02d}" if sec >= 3600 \
                else f"{int(sec // 60)}:{int(sec % 60):02d}"
            p = sec / r["key"] * 1000
            item["pace"] = f"{int(p // 60)}:{int(p % 60):02d}/km"
        out.append(item)
    return out


def records(range_key: str = "12m") -> dict:
    """The dashboard card: per sport, each duration / distance with its best effort in the window,
    and whether it is also the all-time best."""
    if range_key not in RANGES:
        raise ValueError(f"Unknown range {range_key!r}")
    out = {"range": range_key}
    for sport, labels in (("ride", POWER_SECS), ("run", RUN_METRES)):
        window = _best(sport, RANGES[range_key])
        ever = window if RANGES[range_key] is None else _best(sport, None)
        items = []
        for key, label in labels.items():
            r = window.get(float(key))
            best = ever.get(float(key))
            items.append({
                "key": key, "label": label,
                "value": round(r["value"]) if r else None,
                "all_time": bool(r and best and r["external_id"] == best["external_id"]),
                "activity": {"id": r["external_id"], "name": r["name"], "type": r["type"],
                             "date": r["start_time"].date().isoformat(), "url": _link(r)} if r else None,
            })
        out[sport] = items
    return out
