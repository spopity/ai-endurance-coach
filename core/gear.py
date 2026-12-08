"""
Gear (2026-12-08): running shoes, chains and tyres, from the gear the athlete sets on each Strava
activity (the source of truth - Intervals.icu's own gear field isn't used).

- sync(): Strava activities of the last SYNC_DAYS (FULL_DAYS on Sundays, everything with full=True)
  into gear_activities - gear, Strava's distance, indoor or not; then each item in use is refreshed
  from Strava's /gear/{id} (name, its total distance, retired). Nightly with scripts/sync_gear.py.
- status(): per item what needs doing:
  - running shoes (a shoe used for a run in the last SHOE_ACTIVE_DAYS): Strava's total, "plan a
    new pair" from SHOE_KM[0], "replace" from SHOE_KM[1];
  - bikes: the chain from CHAIN_KM since its last record (every ride counts, the trainer too), the
    tyres from TYRE_KM of outdoor riding since theirs (indoor rides don't wear them). Without a record
    the count starts at TRACKED_FROM, the day this began - shown as "since tracking started".
- Two Strava entries can be one bike (e.g. the road bike, and the same bike on the trainer under its
  own name): link() counts the alias's rides on the main bike's chain and tyres; the alias isn't
  listed on its own.
- record(): a chain / tyres change or a chain check (Telegram /gear, or the coach's maintainer); it
  restarts that part's count.
- due(): what crossed a level and wasn't told yet (state/gear_alerts.json) - one Telegram each.
"""
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("AI_COACH_V1.gear")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALERTS = os.path.join(ROOT, "state", "gear_alerts.json")
SETTINGS = os.path.join(ROOT, "state", "gear.json")   # {"same_bike": {alias id: main id}}
SYNC_DAYS, FULL_DAYS = 30, 183
TRACKED_FROM = date(2026, 12, 8)
SHOE_KM = (600, 800)
SHOE_ACTIVE_DAYS = 120
BIKE_ACTIVE_DAYS = 365
CHAIN_KM = 2500     # check the wear (a chain checker), replace at 0.5% (11/12-speed)
TYRE_KM = 3000      # look at the tread and cuts; rear wears about twice as fast as the front
RUN_TYPES = {"Run", "TrailRun", "VirtualRun"}
RIDE_TYPES = {"Ride", "VirtualRide", "GravelRide", "MountainBikeRide", "EBikeRide", "EMountainBikeRide", "Velomobile"}
PARTS = {"chain": "🔗 Chain", "tyres": "🛞 Tyres"}


def _rows(sql: str, params=()) -> list[dict]:
    from core.overview import query
    return query(sql, params)


def _execute(sql: str, params=(), many: list | None = None):
    from core.db import get_connection
    conn = get_connection()
    try:
        with conn, conn.cursor() as cur:
            if many is not None:
                cur.executemany(sql, many)
            else:
                cur.execute(sql, params)
    finally:
        conn.close()


# --- from Strava ---

def _indoor(a: dict) -> bool:
    return bool(a.get("trainer")) or a.get("sport_type") in ("VirtualRide", "VirtualRun")


def sync(full: bool = False, today: date | None = None) -> dict:
    """{activities, gear: [names]} - Strava's activities and the gear in use, into the DB."""
    from core import strava
    today = today or date.today()
    token = strava.access_token()
    days = None if full else FULL_DAYS if today.weekday() == 6 else SYNC_DAYS
    after = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    acts = strava.fetch_activities(token, after=after)
    rows = [(int(a["id"]), a.get("gear_id"), a["start_date"], a.get("sport_type") or a.get("type"),
             _indoor(a), float(a.get("distance") or 0), a.get("elapsed_time")) for a in acts]
    if rows:
        _execute("""INSERT INTO gear_activities (strava_id, gear_id, start_time, sport_type, trainer, distance_m, elapsed_s)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (strava_id) DO UPDATE SET gear_id = EXCLUDED.gear_id, start_time = EXCLUDED.start_time,
                        sport_type = EXCLUDED.sport_type, trainer = EXCLUDED.trainer, distance_m = EXCLUDED.distance_m,
                        elapsed_s = EXCLUDED.elapsed_s;""",
                 many=rows)
        _flag_duplicates([{"id": int(a["id"]), "type": a.get("sport_type") or a.get("type"),
                           "start_time": datetime.fromisoformat(a["start_date"].replace("Z", "+00:00")),
                           "elapsed_time_sec": a.get("elapsed_time"), "gear_id": a.get("gear_id"),
                           "distance": float(a.get("distance") or 0)} for a in acts])
    # Strava's activity list leaves out deleted activities: within the window, drop what is gone.
    if after and rows:
        _execute("DELETE FROM gear_activities WHERE start_time >= %s AND strava_id <> ALL(%s);",
                 (after, [r[0] for r in rows]))
    since = today - timedelta(days=BIKE_ACTIVE_DAYS)
    ids = {r["gear_id"] for r in _rows("SELECT DISTINCT gear_id FROM gear_activities WHERE gear_id IS NOT NULL "
                                       "AND start_time >= %s;", (since,))}
    ids |= {r["id"] for r in _rows("SELECT id FROM gear WHERE NOT retired;")}
    names = []
    for gid in sorted(ids):
        try:
            g = strava._request("GET", f"/gear/{gid}", token).json()
        except Exception as e:
            logger.warning(f"Strava gear {gid} unavailable: {e}")
            continue
        _execute("""INSERT INTO gear (id, kind, name, brand, model, frame_type, distance_m, retired, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (id) DO UPDATE SET kind = EXCLUDED.kind, name = EXCLUDED.name, brand = EXCLUDED.brand,
                        model = EXCLUDED.model, frame_type = EXCLUDED.frame_type, distance_m = EXCLUDED.distance_m,
                        retired = EXCLUDED.retired, updated_at = now();""",
                 (gid, "bike" if gid.startswith("b") else "shoe", g.get("name") or gid, g.get("brand_name"),
                  g.get("model_name"), g.get("frame_type"), g.get("distance"), bool(g.get("retired"))))
        names.append(g.get("name") or gid)
    logger.info(f"Gear synced: {len(rows)} Strava activities, gear {names}.")
    return {"activities": len(rows), "gear": names}


def _flag_duplicates(acts: list[dict]):
    """The same ride uploaded twice (e.g. MyWhoosh and the Edge): the copy - without gear, or the
    shorter one - is flagged `duplicate` and its km don't count (core/indoor.overlapping)."""
    from core.indoor import overlapping
    pairs = overlapping(acts, score=lambda a: (a.get("gear_id") is not None, a.get("distance") or 0, -a["id"]))
    ids = [a["id"] for a in acts]
    _execute("UPDATE gear_activities SET duplicate = false WHERE strava_id = ANY(%s);", (ids,))
    if pairs:
        _execute("UPDATE gear_activities SET duplicate = true WHERE strava_id = ANY(%s);", ([d["id"] for _, d in pairs],))
        logger.info(f"Gear: {len(pairs)} duplicate Strava upload(s) not counted.")


# --- what needs doing ---

def _km(m) -> int:
    return round((m or 0) / 1000)


def _last_service(gid: str, part: str) -> dict | None:
    rows = _rows("SELECT day, note, created_at FROM gear_service WHERE gear_id = %s AND part = %s "
                 "ORDER BY day DESC, id DESC LIMIT 1;", (gid, part))
    return rows[0] if rows else None


def _settings() -> dict:
    try:
        with open(SETTINGS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def aliases() -> dict:
    """{alias id: main id} - Strava entries that are the same physical bike."""
    return _settings().get("same_bike", {})


def link(alias: str, main: str):
    """Counts `alias`'s rides as `main`'s (same bike); link(alias, None) undoes it."""
    data = _settings()
    same = data.setdefault("same_bike", {})
    if main:
        same[alias] = main
    else:
        same.pop(alias, None)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, SETTINGS)


def _start(svc: dict | None) -> datetime:
    """Where a part's count starts: a change recorded for today counts from the moment it was recorded
    (the day's earlier rides were on the old part); one for an earlier day from that day's start."""
    if not svc:
        return datetime.combine(TRACKED_FROM, datetime.min.time(), timezone.utc)
    made = svc.get("created_at")
    if made and made.astimezone(_tz()).date() == svc["day"]:
        return made
    return datetime.combine(svc["day"], datetime.min.time(), _tz())


def _tz():
    from core.schedule import TZ
    return TZ


def _since(ids: list[str], start: datetime, outdoor_only: bool) -> float:
    rows = _rows("SELECT COALESCE(SUM(distance_m), 0) AS m FROM gear_activities WHERE gear_id = ANY(%s) AND start_time >= %s"
                 " AND NOT duplicate"
                 + (" AND NOT trainer" if outdoor_only else "") + ";", (ids, start))
    return float(rows[0]["m"]) if rows else 0.0


def level(km: float, limits: tuple[int, int] | int) -> str:
    """ok / due / over: shoes have two limits (plan a pair, replace); a bike part one (due), over at +20%."""
    lo, hi = limits if isinstance(limits, tuple) else (limits, round(limits * 1.2))
    return "over" if km >= hi else "due" if km >= lo else "ok"


def status(today: date | None = None) -> list[dict]:
    """[{id, name, kind, total_km, items: [{part, km, since, level, text}]}] for the gear in use."""
    today = today or date.today()
    same = aliases()
    gear_rows = _rows("SELECT * FROM gear WHERE NOT retired ORDER BY kind, name;")
    out = []
    for g in gear_rows:
        if g["id"] in same:
            continue   # counted on its main bike
        ids = [g["id"]] + [a for a, m in same.items() if m == g["id"]]
        last = _rows("SELECT max(start_time) AS last, bool_or(sport_type = ANY(%s)) AS runs, bool_or(sport_type = ANY(%s)) AS rides "
                     "FROM gear_activities WHERE gear_id = ANY(%s) AND start_time >= %s;",
                     (list(RUN_TYPES), list(RIDE_TYPES), ids,
                      today - timedelta(days=SHOE_ACTIVE_DAYS if g["kind"] == "shoe" else BIKE_ACTIVE_DAYS)))
        used = last[0] if last else {}
        also = [x for x in gear_rows if x["id"] in ids[1:]]
        item = {"id": g["id"], "name": g["name"] + (f" (+ {', '.join(x['name'] for x in also)})" if also else ""), "kind": g["kind"],
                "brand": g.get("brand"), "model": g.get("model"), "last_used": used.get("last") and used["last"].isoformat(),
                "total_km": _km(sum(x["distance_m"] or 0 for x in [g] + also)), "items": []}
        if g["kind"] == "shoe":
            if not used.get("runs"):
                continue   # walking / hiking shoes: not tracked
            km = item["total_km"]
            lv = level(km, SHOE_KM)
            item["items"].append({"part": "shoes", "km": km, "since": None, "level": lv, "limit": SHOE_KM[0],
                                  "max": SHOE_KM[1], "note": None, "text": {
                "ok": f"{km} km", "due": f"{km} km - plan a new pair (most running shoes last {SHOE_KM[0]}-{SHOE_KM[1]} km)",
                "over": f"{km} km - time to replace them (past {SHOE_KM[1]} km)"}[lv]})
        else:
            if not used.get("rides"):
                continue
            for part, limit, outdoor in (("chain", CHAIN_KM, False), ("tyres", TYRE_KM, True)):
                svc = _last_service(g["id"], part)
                since = svc["day"] if svc else TRACKED_FROM
                km = _km(_since(ids, _start(svc), outdoor))
                lv = level(km, limit)
                where = f"since {since:%d.%m.%Y}" + (f" ({svc['note']})" if svc and svc.get("note") != "replaced" else "") \
                    if svc else "since tracking started - no change recorded yet"
                what = f"{km} km{' outdoors' if outdoor else ''} {where}"
                if lv != "ok":
                    what += (" - check the wear (chain checker; replace at 0.5%)" if part == "chain"
                             else " - check the tread and cuts (the rear goes first)")
                item["items"].append({"part": part, "km": km, "since": since.isoformat(), "level": lv, "limit": limit,
                                      "max": round(limit * 1.2), "note": svc and svc.get("note"), "outdoor_only": outdoor,
                                      "text": what})
        out.append(item)
    return out


def text(items: list[dict] | None = None) -> str:
    items = status() if items is None else items
    if not items:
        return "No gear in use on Strava yet."
    icon = {"ok": "✅", "due": "🟠", "over": "🔴"}
    lines = ["**Gear** (from Strava)"]
    for g in items:
        lines.append(f"\n{'👟' if g['kind'] == 'shoe' else '🚲'} **{g['name']}** - {g['total_km']} km in all")
        for i in g["items"]:
            label = "" if i["part"] == "shoes" else PARTS[i["part"]] + ": "
            lines.append(f"{icon[i['level']]} {label}{i['text']}")
    return "\n".join(lines)


def context() -> list[str]:
    """For the coach: only what needs doing (empty when all is fine)."""
    return [f"{g['name']}: {('' if i['part'] == 'shoes' else i['part'] + ' ')}{i['text']}"
            for g in status() for i in g["items"] if i["level"] != "ok"]


# --- records and alerts ---

def record(gid: str, part: str, day: date | None = None, note: str = "replaced"):
    if part not in PARTS:
        raise ValueError(f"part must be one of {sorted(PARTS)}")
    if not _rows("SELECT 1 AS x FROM gear WHERE id = %s;", (gid,)):
        raise ValueError(f"unknown gear {gid}")
    _execute("INSERT INTO gear_service (gear_id, part, day, note) VALUES (%s, %s, %s, %s);",
             (gid, part, day or date.today(), note))
    logger.info(f"Gear {gid}: {part} {note} on {day or date.today()}.")


def _alerts() -> dict:
    try:
        with open(ALERTS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def due(items: list[dict] | None = None, mark: bool = True) -> list[str]:
    """Lines for what reached a new level since the last alert (shoes: due, over; a bike part: due,
    over - again after its next record)."""
    items = status() if items is None else items
    sent = _alerts()
    out, keep = [], {}
    for g in items:
        for i in g["items"]:
            if i["level"] == "ok":
                continue
            key = f"{g['id']}|{i['part']}|{i['since']}"
            keep[key] = sent.get(key, [])
            if i["level"] not in keep[key]:
                label = "" if i["part"] == "shoes" else PARTS[i["part"]].split(" ", 1)[1].lower() + ": "
                out.append(f"{'👟' if g['kind'] == 'shoe' else '🚲'} {g['name']} - {label}{i['text']}")
                keep[key] = keep[key] + [i["level"]]
    if mark:
        tmp = ALERTS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(keep, f)
        os.replace(tmp, ALERTS)
    return out
