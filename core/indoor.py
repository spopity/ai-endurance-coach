"""
Indoor riding helpers (2026-12-08, before a possible switch to MyWhoosh in February):

- ftp_watch(): the indoor apps (MyWhoosh, TrainingPeaks Virtual) scale a workout's % targets by THEIR
  OWN FTP, while the coach writes them against the FTP set in Intervals.icu (core/workouts.py rescales
  them when the coach trains on eFTP). So the apps' FTP must equal the Intervals.icu set FTP. When that
  changes, one Telegram says so. The first run only records the value.
- Duplicate recordings: the same ride recorded twice (the indoor app's upload and the Edge, or the
  watch and the Edge) would count its load twice. check_duplicates() finds rides (or runs) that overlap
  by at least OVERLAP_SHARE of the shorter one, keeps the better recording - power and heart rate, a
  head unit or watch over an app (it has the strap's beat-to-beat data), then the longer one - and marks
  the other `superseded_by` the kept one, so the coach counts it once. Intervals.icu's own fitness
  numbers still count both until the copy is deleted there: the Telegram bot asks once per pair
  (Delete the copy in Intervals.icu / Keep both - not a duplicate). state/duplicates.json.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta

logger = logging.getLogger("AI_COACH_V1.indoor")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FTP_STATE = os.path.join(ROOT, "state", "indoor_ftp.json")
DUPES = os.path.join(ROOT, "state", "duplicates.json")
LOOKBACK_DAYS = 14
OVERLAP_SHARE = 0.6
FAMILIES = {"ride": ("Ride", "VirtualRide", "GravelRide", "MountainBikeRide", "EBikeRide"),
            "run": ("Run", "VirtualRun", "TrailRun")}
APP_DEVICE = re.compile(r"virtual|mywhoosh|zwift|rouvy|trainerroad|systm|kinomap|bkool|fulgaz|wahoo x", re.I)


def _read(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, default=str)
    os.replace(tmp, path)


def _tz():
    from core.schedule import TZ
    return TZ


# --- FTP ---

def ftp_watch(notify=None) -> str | None:
    """Telegram when the FTP set in Intervals.icu changed since last time. Returns the message."""
    from core.overview import query
    rows = query("SELECT ftp FROM athlete_profile WHERE id = 1;")
    if not rows or not rows[0]["ftp"]:
        return None
    ftp = round(float(rows[0]["ftp"]))
    seen = _read(FTP_STATE)
    if seen.get("ftp") == ftp:
        return None
    _write(FTP_STATE, {"ftp": ftp, "at": datetime.now(_tz()).isoformat(timespec="minutes")})
    if not seen:
        return None   # first run: the baseline
    text = (f"⚙️ Your FTP in Intervals.icu is now {ftp} W (was {seen['ftp']} W).\n"
            f"Set {ftp} W as the FTP in your indoor app too (MyWhoosh / TrainingPeaks Virtual): it scales the "
            "workouts' % targets by its own FTP. Use this number, not eFTP, and don't accept the app's own FTP "
            "suggestions.")
    if notify is None:
        from core.db import load_env
        from core.notify import notify_telegram
        notify_telegram(load_env(), text, source="indoor_ftp")
    else:
        notify(text)
    logger.info(f"Intervals.icu FTP {seen['ftp']} -> {ftp} W: indoor app reminder sent.")
    return text


# --- duplicate recordings ---

def _score(a: dict) -> tuple:
    """Higher is the better recording to keep."""
    return (a.get("avg_power_w") is not None, a.get("avg_hr") is not None,
            not APP_DEVICE.search(a.get("device_name") or ""), a.get("elapsed_time_sec") or 0, -a["id"])


def overlapping(rows: list[dict], score=None) -> list[tuple[dict, dict]]:
    """(keep, drop) pairs among `rows` (start_time, elapsed_time_sec, type, ...): same sport family,
    overlapping by at least OVERLAP_SHARE of the shorter recording."""
    fam = {t: f for f, ts in FAMILIES.items() for t in ts}
    rows = sorted((r for r in rows if r.get("type") in fam and r.get("elapsed_time_sec")), key=lambda r: r["start_time"])
    out, dropped = [], set()
    for i, a in enumerate(rows):
        a_end = a["start_time"] + timedelta(seconds=a["elapsed_time_sec"])
        for b in rows[i + 1:]:
            if b["start_time"] >= a_end:
                break
            if fam[a["type"]] != fam[b["type"]] or a["id"] in dropped or b["id"] in dropped:
                continue
            b_end = b["start_time"] + timedelta(seconds=b["elapsed_time_sec"])
            shared = (min(a_end, b_end) - max(a["start_time"], b["start_time"])).total_seconds()
            if shared >= OVERLAP_SHARE * min(a["elapsed_time_sec"], b["elapsed_time_sec"]):
                sc = score or _score
                keep, drop = (a, b) if sc(a) >= sc(b) else (b, a)
                out.append((keep, drop))
                dropped.add(drop["id"])
    return out


def _label(a: dict) -> str:
    load = f", load {a['training_load']:.0f}" if a.get("training_load") is not None else ""
    return f"{a.get('device_name') or 'unknown device'} ({(a.get('elapsed_time_sec') or 0) // 60} min{load})"


def check_duplicates(now: datetime | None = None) -> list[dict]:
    """Marks new duplicate recordings of the last LOOKBACK_DAYS superseded; returns the new pairs."""
    from core.overview import query
    from core.strava_notes import _execute
    now = now or datetime.now(_tz())
    rows = query("""SELECT id, external_id, name, type, device_name, start_time, elapsed_time_sec, avg_power_w, avg_hr,
                           training_load FROM activities WHERE superseded_by IS NULL AND start_time >= %s;""",
                 (now - timedelta(days=LOOKBACK_DAYS),))
    known = _read(DUPES)
    new = []
    for keep, drop in overlapping(rows):
        key = str(drop["id"])
        if key in known:   # answered "keep both" (or already handled): leave it
            continue
        _execute("UPDATE activities SET superseded_by = %s WHERE id = %s;", (keep["id"], drop["id"]))
        entry = {"drop": drop["id"], "keep": keep["id"], "drop_external": drop["external_id"],
                 "day": keep["start_time"].astimezone(_tz()).date().isoformat(), "name": keep.get("name"),
                 "keep_label": _label(keep), "drop_label": _label(drop), "status": "marked", "sent": False,
                 "at": now.isoformat(timespec="minutes")}
        known[key] = entry
        new.append(entry)
        logger.info(f"Duplicate recording: {entry['drop_label']} counted once with {entry['keep_label']}.")
    if new:
        cutoff = (now - timedelta(days=90)).date().isoformat()
        _write(DUPES, {k: v for k, v in known.items() if v["day"] >= cutoff})
    return new


def unsent() -> list[dict]:
    return [v for v in _read(DUPES).values() if not v.get("sent") and v["status"] == "marked"]


def mark_sent(drop_id: int):
    data = _read(DUPES)
    if str(drop_id) in data:
        data[str(drop_id)]["sent"] = True
        _write(DUPES, data)


def message(e: dict) -> str:
    return (f"👯 The same session was recorded twice on {e['day']} ({e['name'] or 'activity'}):\n"
            f"• kept: {e['keep_label']}\n• copy: {e['drop_label']}\n"
            "The coach counts it once now. Intervals.icu still counts both in its fitness numbers until the "
            "copy is deleted there.")


def resolve(drop_id: int, action: str) -> str:
    """'delete': the copy is deleted on Intervals.icu; 'keep': not a duplicate - both count again."""
    from core.strava_notes import _execute
    data = _read(DUPES)
    e = data.get(str(drop_id))
    if not e:
        raise ValueError("unknown duplicate")
    if action == "delete":
        from core.workouts import BASE_URL
        from core.db import load_env
        import requests
        env = load_env()
        resp = requests.delete(f"{BASE_URL}/api/v1/activity/{e['drop_external']}",
                               auth=("API_KEY", env["INTERVALS_API_KEY"]), timeout=30)
        if resp.status_code >= 300 and resp.status_code != 404:
            raise RuntimeError(f"Intervals.icu said {resp.status_code}: {resp.text[:150]}")
        e["status"] = "deleted"
        out = f"🗑 Deleted the copy ({e['drop_label']}) on Intervals.icu."
    elif action == "keep":
        _execute("UPDATE activities SET superseded_by = NULL WHERE id = %s;", (drop_id,))
        e["status"] = "kept"
        out = "↩️ Kept both - they count as two sessions again."
    else:
        raise ValueError(f"unknown action {action!r}")
    e["sent"] = True
    _write(DUPES, data)
    logger.info(f"Duplicate {drop_id}: {e['status']}.")
    return out
