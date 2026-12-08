"""
Today's plan: decided once in the morning, then locked, so every channel shows the same
session all day. (2026-12-02: one day's session reached the athlete in five versions within a few
hours - the plan's text, the coach's own trim, the workout, a re-plan after the check-in and a
chat change - because each step wrote the session again and sent a message.)

- decide(): after the morning check (last night's sleep and HRV, and the athlete's check-in -
  or the cutoff). Today's sessions are day 1 of the 7-day plan (core/schedule.py): laid out in
  code from the real data and the plan towards the goals, with that morning's readiness already
  applied (amber: one rep fewer / ~20% shorter; red: easy). Stored in state/today/<date>.json as
  version 1.
- Everything reads today from it: the 7-day plan honours the lock (schedule.build), so the
  workouts on Intervals.icu, the dashboard, the briefing, the next session and the coach's
  context name the same session, with the same numbers.
- It changes only on a real event - check(): readiness got WORSE than at the lock (a check-in
  answer such as ill / unwell / very tired, a session's feedback, late night data; the morning
  level never improves during the day, core/readiness.py), or today's availability changed
  (sick, limited, a pinned session the athlete applied). Then today is laid out again, and only
  if the sessions really differ the version goes up and `history` says why. The Telegram bot
  edits its morning message in place (`message` holds which one, and which version it shows).

A day with no lock yet (before the morning check) is provisional: the plan is shown as it
stands, marked "final after the morning check".
"""
import json
import logging
import os
from datetime import date, datetime, timedelta

logger = logging.getLogger("AI_COACH_V1.today")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state", "today")
KEEP_DAYS = 30
RANK = {"green": 0, "amber": 1, "red": 2}
SESSION_KEYS = ("kind", "sport", "title", "detail", "note", "adjust", "pinned", "hard", "key")


def _tz():
    from core.schedule import TZ
    return TZ


def local_today() -> date:
    return datetime.now(_tz()).date()


def _now() -> str:
    return datetime.now(_tz()).isoformat(timespec="minutes")


def _path(d: date) -> str:
    return os.path.join(STATE_DIR, f"{d.isoformat()}.json")


def load(d: date | None = None) -> dict | None:
    """The locked plan of day `d` (default today), or None before the morning check."""
    try:
        with open(_path(d or local_today())) as f:
            plan = json.load(f)
        return plan if plan.get("sessions") is not None else None
    except (OSError, ValueError):
        return None


def _save(plan: dict):
    os.makedirs(STATE_DIR, exist_ok=True)
    path = _path(date.fromisoformat(plan["date"]))
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(plan, f, indent=1)
    os.replace(tmp, path)
    cutoff = date.today() - timedelta(days=KEEP_DAYS)
    for name in os.listdir(STATE_DIR):
        try:
            if date.fromisoformat(name[:10]) < cutoff:
                os.remove(os.path.join(STATE_DIR, name))
        except (ValueError, OSError):
            pass


# --- inputs ---

def _readiness() -> dict:
    from core.readiness import current_readiness
    return current_readiness()


def _availability_key(d: date) -> dict:
    """What of today's availability shapes the plan: status, max minutes, the pinned session."""
    from core import availability
    data = availability.load()
    st = availability.day_status(d, data)
    pin = availability.planned_session(d, data)
    return {"status": st and st["kind"], "max_minutes": st and st.get("max_minutes"),
            "pin": pin and pin["session"], **({"pin_parts": pin["parts"]} if pin and pin.get("parts") else {})}


def _day(d: date, readiness: dict | None, use_lock: bool) -> dict:
    """Day `d` of the 7-day plan: {status, max_minutes, sessions}. Without the lock it is laid out
    afresh (the morning decision, or a re-check after an event)."""
    from core.schedule import build
    plan = build(d, readiness=readiness, use_lock=use_lock)
    day = next((x for x in plan["days"] if x["date"] == d.isoformat()), None)
    if not day:   # today's training is done (or nothing is left of it)
        return {"status": "done", "max_minutes": None, "sessions": []}
    return {"status": day["status"], "max_minutes": day["max_minutes"],
            "sessions": [{k: s.get(k) for k in SESSION_KEYS} for s in day["sessions"]]}


def _sig(sessions: list[dict]) -> list:
    return [(s["kind"], s["detail"], s.get("note")) for s in sessions]


def summary(sessions: list[dict]) -> str:
    """One line: the sessions as the athlete reads them."""
    if not sessions:
        return "Rest"
    return " + ".join(f"{s['title']}: {s['detail']}" for s in sessions)


# --- decide, check ---

def decide(d: date | None = None, morning: dict | None = None, reason: str = "morning check") -> dict:
    """Locks today's plan (once: an existing lock is returned as it is). `morning` is the frozen
    morning readiness (core/readiness.freeze_morning) - what was missing goes on record."""
    d = d or local_today()
    existing = load(d)
    if existing:
        return existing
    r = _readiness()
    day = _day(d, r, use_lock=False)
    plan = {
        "date": d.isoformat(), "version": 1, "decided_at": _now(), "reason": reason,
        "level": r["level"], "verdict": r["verdict"], "missing": (morning or {}).get("missing", []),
        "status": day["status"], "max_minutes": day["max_minutes"], "sessions": day["sessions"],
        "availability": _availability_key(d), "why": None, "message": None,
        "history": [{"version": 1, "at": _now(), "reason": reason, "sessions": summary(day["sessions"])}],
    }
    _save(plan)
    logger.info(f"Today's plan locked for {d} ({r['level']}): {summary(day['sessions'])}")
    return plan


def check(d: date | None = None) -> dict | None:
    """Re-checks the lock against what may change it. Returns {plan, reason, before} when today's
    sessions changed (the version went up), else None. Safe to call often (after every sync, on
    every check-in answer): nothing changes without a reason."""
    d = d or local_today()
    plan = load(d)
    if not plan:
        return None
    r = _readiness()
    avail = _availability_key(d)
    reasons = []
    if RANK.get(r["level"], 0) > RANK.get(plan["level"], 0):
        reasons.append(f"readiness is {r['level']} now ({r['verdict']})")
    if avail != plan.get("availability"):
        reasons.append("today's availability changed")
    if not reasons:
        return None
    reason = "; ".join(reasons)
    from core.schedule import kinds_left
    left = kinds_left(d, [s["kind"] for s in plan["sessions"]])
    current = [s for s in plan["sessions"] if s["kind"] in left]     # the lock, minus what's done
    fresh = _day(d, r, use_lock=False)
    plan.update(level=r["level"], verdict=r["verdict"], availability=avail)
    if _sig(fresh["sessions"]) == _sig(current):
        _save(plan)
        logger.info(f"Today's plan re-checked ({reason}) - unchanged.")
        return None
    before = summary(current)
    plan["version"] += 1
    plan.update(status=fresh["status"], max_minutes=fresh["max_minutes"], sessions=fresh["sessions"],
                why=None, reason=reason)
    plan["history"].append({"version": plan["version"], "at": _now(), "reason": reason,
                            "sessions": summary(fresh["sessions"])})
    _save(plan)
    logger.info(f"Today's plan v{plan['version']} ({reason}): {summary(fresh['sessions'])}")
    return {"plan": plan, "reason": reason, "before": before}


def set_why(why: str | None, d: date | None = None):
    """The coach's one-line reason for today's sessions (core/next_session.py)."""
    plan = load(d)
    if plan and why and plan.get("why") != why:
        plan["why"] = why
        _save(plan)


def set_message(chat_id: int, message_id: int, version: int, d: date | None = None):
    """Which Telegram message shows today's plan, and which version it shows."""
    plan = load(d)
    if plan:
        plan["message"] = {"chat_id": chat_id, "message_id": message_id, "version": version}
        _save(plan)


def message_behind(d: date | None = None) -> dict | None:
    """The plan, when its Telegram message shows an older version (the bot edits it)."""
    plan = load(d)
    m = (plan or {}).get("message")
    return plan if m and m.get("version", 0) < plan["version"] else None
