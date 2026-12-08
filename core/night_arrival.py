"""
When does last night's data reach us? (2026-12-08: since the 08:00 cutoff of 2026-12-02 every
morning decision was made without last night's sleep and HRV, though the night had ended by
06:40-09:30. Before changing the cutoff we measure first.)

After every sync (core/chat.run_sync, every 30 min and every few minutes of the morning loop)
`note()` records, per local day, the first time each of today's night values was stored:
sleep, HRV and the watch's resting HR - next to when the sleep ended and when the morning
decision was made (state/today/<date>.json). Kept in state/night_arrivals.json for KEEP_DAYS.

`summary()` gives, over the last days, how long after waking the night arrived and how often
it was in before the decision - for the weekly review and for choosing the cutoff.
"""
import json
import logging
import os
from datetime import date, datetime, timedelta
from statistics import median

from core.overview import query

logger = logging.getLogger("AI_COACH_V1.night_arrival")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "state", "night_arrivals.json")
KEEP_DAYS = 60
FIELDS = {"sleep": "sleep_end", "hrv": "hrv", "resting_hr": "resting_hr"}


def _tz():
    from core.schedule import TZ
    return TZ


def _load() -> dict:
    try:
        with open(PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(data: dict):
    cutoff = (datetime.now(_tz()).date() - timedelta(days=KEEP_DAYS)).isoformat()
    data = {k: v for k, v in data.items() if k >= cutoff}
    tmp = PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, PATH)


def _decided_at(d: date) -> str | None:
    from core import today as today_plan
    plan = today_plan.load(d)
    if plan and plan.get("evening"):   # locked the evening before: the morning check is the decision
        return (plan.get("morning") or {}).get("at")
    return plan and plan.get("decided_at")


def note(now: datetime | None = None) -> dict:
    """Records the first time each of today's night values is in the database. Returns today's entry."""
    tz = _tz()
    now = now or datetime.now(tz)
    d = now.date()
    rows = query("SELECT sleep_end, hrv, resting_hr FROM daily_metrics WHERE day = %s;", (d,))
    r = rows[0] if rows else {}
    data = _load()
    entry = data.get(d.isoformat(), {})
    changed = False
    for name, col in FIELDS.items():
        if r.get(col) is not None and not entry.get(name):
            entry[name] = now.isoformat(timespec="minutes")
            changed = True
            logger.info(f"Last night's {name} arrived at {now:%H:%M}.")
    if r.get("sleep_end") and not entry.get("woke"):
        entry["woke"] = r["sleep_end"].astimezone(tz).isoformat(timespec="minutes")
        changed = True
    if not entry.get("decided") and (dec := _decided_at(d)):
        entry["decided"] = dec
        changed = True
    if changed:
        data[d.isoformat()] = entry
        _save(data)
    return entry


def _minutes(a: str | None, b: str | None) -> int | None:
    if not (a and b):
        return None
    return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60)


def summary(days: int = 14, today: date | None = None) -> dict | None:
    """Over the last `days`: {days, in_before_decision, lag_after_waking_min (median), arrived_at
    (median local time), decided_at (median), late: [dates the night came after the decision]}.
    None while there is nothing recorded."""
    today = today or datetime.now(_tz()).date()
    data = _load()
    rows = [(k, v) for k, v in sorted(data.items()) if not v.get("unknown")   # logging began that day
            and (today - timedelta(days=days)).isoformat() <= k <= today.isoformat()]
    if not rows:
        return None

    def night_in(v):   # the decision needs sleep and HRV
        times = [v.get("sleep"), v.get("hrv")]
        return max(times) if all(times) else None

    def clock(ts):
        t = datetime.fromisoformat(ts)
        return t.hour * 60 + t.minute

    def hhmm(m):
        return f"{int(m) // 60:02d}:{int(m) % 60:02d}" if m is not None else None

    arrived = [night_in(v) for _, v in rows]
    lags = [m for (_, v), a in zip(rows, arrived) if (m := _minutes(v.get("woke"), a)) is not None]
    decided = [v["decided"] for _, v in rows if v.get("decided")]
    with_both = [(k, a, v["decided"]) for (k, v), a in zip(rows, arrived) if v.get("decided")]
    late = [k for k, a, dec in with_both if not a or a > dec]
    return {
        "days": len(rows),
        "in_before_decision": f"{len(with_both) - len(late)}/{len(with_both)}",
        "lag_after_waking_min": round(median(lags)) if lags else None,
        "arrived_at": hhmm(median(clock(a) for a in arrived if a)) if any(arrived) else None,
        "decided_at": hhmm(median(clock(x) for x in decided)) if decided else None,
        "late": late,
    }


def text(days: int = 14) -> str | None:
    s = summary(days)
    if not s:
        return None
    return (f"Night data, last {s['days']} days: in before the morning decision on {s['in_before_decision']} "
            f"days; it arrives ~{s['arrived_at'] or '?'} (median), {s['lag_after_waking_min'] or '?'} min after "
            f"waking; decisions ~{s['decided_at'] or '?'}.")
