"""
The evening before (2026-12-08, the athlete's request): tomorrow's workouts on Intervals.icu at 21:05,
so the session can be seen there (and on the watch) without Telegram.

run() - ai-coach-evening.timer, after the 21:00 self-check:
1. Held back when tonight's self-check found a problem on tomorrow: nothing is locked or sent, the
   morning does it as before (and says so in Telegram).
2. Tomorrow is locked from the evening's data (core/today.decide_evening).
3. Its workouts go to Intervals.icu (core/workouts.push, now): a new event, or the same event updated.
   A workout the athlete skipped stays skipped.
4. One Telegram line: what is on Intervals for tomorrow, and what the morning may still change.

The morning check only makes it easier (core/today.review_morning): red, illness or a changed
availability change it at once and the same event is updated (core/workouts.morning_sync); amber
asks first (Shorten / Keep under the morning message).
"""
import json
import logging
import os
from datetime import date, datetime, timedelta

logger = logging.getLogger("AI_COACH_V1.evening")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELFCHECK_LAST = os.path.join(ROOT, "state", "selfcheck", "last.json")
EARLIEST_HOUR = 18


def _tz():
    from core.schedule import TZ
    return TZ


# Problems without a day that still make tomorrow's plan suspect (the plan itself doesn't build or
# isn't stable). "next session differs" and the like don't touch the workout.
BLOCKING_CHECKS = {"plan builds", "plan is deterministic", "tomorrow builds", "tomorrow's rules", "week rules",
                   "pins read right", "workouts"}


def blocking_problems(tomorrow: date, now: datetime) -> list[dict]:
    """Tonight's self-check problems on tomorrow, or about the plan as a whole."""
    try:
        with open(SELFCHECK_LAST) as f:
            last = json.load(f)
    except (OSError, ValueError):
        return []
    at = last.get("at")
    if not at or datetime.fromisoformat(at).astimezone(_tz()).date() != now.date():
        return []
    return [p for p in last.get("problems", [])
            if p.get("day") == tomorrow.isoformat() or (not p.get("day") and p["check"] in BLOCKING_CHECKS)]


def run(now: datetime | None = None) -> dict:
    """{date, held, locked, sent: [lines], failed: [lines], text}."""
    from core import today as today_plan, workouts
    now = now or datetime.now(_tz())
    tomorrow = now.date() + timedelta(days=1)
    out = {"date": tomorrow.isoformat(), "held": None, "locked": False, "sent": [], "failed": [], "text": None}
    if now.hour < EARLIEST_HOUR:   # a late start after midnight would lock the day after tomorrow
        logger.warning(f"Evening plan not run at {now:%H:%M} (from {EARLIEST_HOUR}:00 only).")
        return out
    if (problems := blocking_problems(tomorrow, now)):
        out["held"] = problems
        out["text"] = (f"⏸ Tomorrow's workout is held back tonight - the self-check found "
                       f"{'a problem' if len(problems) == 1 else f'{len(problems)} problems'} "
                       f"({', '.join(sorted({p['check'] for p in problems}))}). "
                       "It goes to Intervals.icu after the morning check, as before.")
        logger.warning(f"Evening plan for {tomorrow} held back: {problems}")
        return out
    plan = today_plan.decide_evening(tomorrow)
    out["locked"] = True
    day = workouts.for_day(tomorrow)
    if day["date"] != tomorrow.isoformat():
        logger.warning(f"Evening plan: the 7-day plan has no {tomorrow}.")
        return out
    for w in day["workouts"]:
        if not w.get("in_plan") or w.get("done") or w["status"] == "skipped":
            continue
        name = w["name"].replace(" (AI coach)", "")
        mins = f" · {w['moving_time_sec'] // 60} min" if w.get("moving_time_sec") else ""
        if w["status"] == "pushed" and not w.get("changed"):
            out["sent"].append(f"{name}{mins}")
            continue
        try:
            p = workouts.push(tomorrow.isoformat(), w["kind"], now=True)
            mins = f" · {p['moving_time_sec'] // 60} min" if p.get("moving_time_sec") else ""
            out["sent"].append(f"{p['name'].replace(' (AI coach)', '')}{mins}")
        except Exception as e:
            logger.warning(f"Evening push of {w['kind']} for {tomorrow} failed: {e}")
            out["failed"].append(f"{name} ({e})")
    out["text"] = text(plan, out, day)
    logger.info(f"Evening plan for {tomorrow}: sent {out['sent']}, failed {out['failed']}.")
    return out


def text(plan: dict, out: dict, day: dict) -> str | None:
    """The one Telegram message of the evening (None on a day without training)."""
    d = date.fromisoformat(out["date"])
    head = f"📅 Tomorrow, {d:%a %d.%m.}"
    if not plan["sessions"]:
        status = plan.get("status") or "rest"
        return None if status not in ("available", "rest") else f"{head}: rest day."
    lines = []
    if out["sent"]:
        lines.append(f"{head} - on Intervals.icu now:")
        lines += [f"• {x}" for x in out["sent"]]
    else:
        lines.append(f"{head}:")
    lines += [f"⚠️ Not sent: {x} - it goes up after the morning check." for x in out["failed"]]
    weather = next((x for x in [_weather(day)] if x), None)
    if weather:
        lines.append(weather)
    lines.append("The morning check can only make it easier: red or illness changes it at once, amber asks you first.")
    return "\n".join(lines)


def _weather(day: dict) -> str | None:
    try:
        from core.briefing import _weather_line
        return next((x for w in day["workouts"] if w.get("in_plan") and (x := _weather_line(day, w))), None)
    except Exception as e:
        logger.warning(f"Evening weather line unavailable: {e}")
        return None
