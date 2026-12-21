"""
The "next session" after a new activity - stored on the activity, so the dashboard, the
briefing and the chat all point to the same session.

Since 2026-12-02 the session itself comes from code (code_session): the next day with training
in the 7-day plan (core/schedule.py) - today's locked plan (core/today.py) while it has sessions
left. Readiness, return to training, availability and pinned sessions are already applied there.
The head coach (all its rules, readiness, the injury check) only writes the one-line WHY; it can
no longer re-word, trim or replace the session, which is what made the same day's session read
"3x10" in one message and "2x10" in the next. When the plan's session changes (a new lock
version, a pin applied), refresh() decides again.

Only the most recent activity gets one: once something newer is logged, the old
"next session" is history and nobody should repeat it. Without a new activity the
decision doesn't sit there forever: refresh() re-decides it once it is MAX_AGE_HOURS
old (run after every sync) and every morning before the briefing (with last night's
sleep/HRV), with the days since the last training in the prompt - so a skipped
session turns into a fresh plan instead of waiting to be done.

The athlete can change it from a chat, but never silently: when they ask, the coach
calls propose() (a pending row in next_session_proposals), and the decision is only
replaced when they tap Apply in Telegram or on the dashboard (apply_proposal).
"""
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

from core.db import get_connection
from core.overview import query
from core.api_log import trigger
from core.gym import gym_focus

logger = logging.getLogger("AI_COACH_V1.next_session")

MAX_AGE_HOURS = 24        # re-decided after this long without a new activity
MORNING_MIN_AGE_HOURS = 8  # the morning re-check leaves a decision made since last evening alone
RECENT_ACTIVITY_HOURS = 36  # a Strava note still gets a next session for an activity this old

WHY_PROMPT = (
    "My next session is set by my training plan - laid out in code from my data, readiness, availability and the "
    "plan towards my goals: \"{line}\". In ONE short sentence, say why this is the right next session now (readiness, "
    "last night, my feedback, the week's plan, my goals). Do not change, trim, add to or replace the session, and "
    "don't repeat it. Only if a safety rule clearly forbids it (illness, a HIGH injury flag), say that instead. "
    "Answer exactly one line:\nWhy: <reason>"
)


def _cutoff(hours: float = MAX_AGE_HOURS) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


def is_current(a: dict, require_recent: bool = True) -> bool:
    """Is `a` the most recent activity (and, with require_recent, recent enough that
    'next session' still means something)?"""
    if require_recent and a["start_time"] < _cutoff(RECENT_ACTIVITY_HOURS):
        return False
    newer = query("SELECT 1 FROM activities WHERE superseded_by IS NULL AND start_time > %s LIMIT 1;",
                  (a["start_time"],))
    return not newer


def _stored(external_id: str) -> str | None:
    """The activity's decision, unless it's stale."""
    rows = query("""
        SELECT next_session FROM activities
        WHERE external_id = %s AND superseded_by IS NULL AND next_session_at >= %s;
    """, (external_id, _cutoff()))
    return rows[0]["next_session"] if rows else None


def code_session(now: datetime | None = None) -> dict | None:
    """The next session from the 7-day plan: {date, line, today, provisional, sessions} - today's
    sessions while any are left (the morning's locked plan), else the next day with training."""
    from core.schedule import _today, build   # lazy: core.schedule imports a lot
    from core import today as today_plan
    plan = build()
    day = next((d for d in plan["days"] if d["sessions"]), None)
    if not day:
        return {"date": None, "line": "Rest - no training in the next 7 days (see availability)", "today": False,
                "provisional": False, "sessions": []}
    is_today = day["date"] == _today().isoformat()
    from core.schedule import session_text
    line = " + ".join(session_text(s) + (f" ({s['note']})" if s.get("note") else "")
                      for s in day["sessions"])
    if not is_today:
        line = f"{day['weekday']} {day['date'][8:]}.{day['date'][5:7]}. - {line}"
    return {"date": day["date"], "line": line, "today": is_today, "sessions": day["sessions"],
            "provisional": not (is_today and today_plan.load() is not None)}


def get_or_decide(a: dict, require_recent: bool = True, redo: bool = False) -> str | None:
    """The stored decision for activity `a`, deciding it now if needed (always, with `redo`).
    None when `a` isn't the latest activity (or the coach couldn't be reached).
    The session line comes from code (code_session); the coach adds the why.
    The dashboard passes require_recent=False: after rest days the latest activity is old, but
    the athlete still wants a next session. Blocking - call via asyncio.to_thread."""
    if not is_current(a, require_recent):
        return None
    stored = None if redo else _stored(a["external_id"])
    if stored:
        return stored
    from core.chat import ask_supervisor_sync  # lazy: core.chat imports the whole agent graph
    from core import today as today_plan

    nxt = code_session()
    prompt = WHY_PROMPT.format(line=nxt["line"])
    if gym := gym_focus(a["type"], a["name"]):
        prompt += f"\nMy last session, {a['type']} \"{a['name']}\": {gym}."
    try:
        with trigger("next_session"):
            _, answer = ask_supervisor_sync(prompt, agent="ai_coach")
        why = why_line(answer) or " ".join(answer.split())
    except Exception as e:
        logger.error(f"Next-session reason for {a['external_id']} failed: {e}", exc_info=True)
        why = None
    if not why:   # the session stands without the coach: say what shaped it
        notes = [s["note"] for s in nxt["sessions"] if s.get("note")]
        why = notes[0] if notes else "Next in your 7-day plan."
    text = f"Session: {nxt['line']}\nWhy: {why}"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # First decision wins if two processes raced (Strava timer vs dashboard).
            cur.execute("""
                UPDATE activities SET next_session = %s, next_session_at = now(), next_session_source = 'coach'
                WHERE external_id = %s AND superseded_by IS NULL
                  AND (next_session IS NULL OR next_session_at < %s OR %s);
            """, (text, a["external_id"], _cutoff(), redo))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"Next session decided after {a['external_id']}: {text!r}")
    if nxt["today"]:
        today_plan.set_why(why)
    return _stored(a["external_id"]) or text


def invalidate():
    """Marks the current decision stale (availability or check-in changed), so refresh() and
    the dashboard decide afresh - an athlete-applied choice included, since it predates the change."""
    a = latest_activity()
    if not a or not a["next_session"]:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE activities SET next_session_at = %s, next_session_source = 'coach' "
                        "WHERE external_id = %s AND superseded_by IS NULL;",
                        (_cutoff(MAX_AGE_HOURS + 1), a["external_id"]))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"Next session after {a['external_id']} marked stale.")


def replan() -> str | None:
    """After the athlete's situation changed (availability, check-in, an applied change):
    recompute the week's plan (targets shrink for days off), re-check today's locked plan
    (core/today.check) and decide the next session again. Blocking."""
    from core.periodization import update_plan  # lazy: only needed here
    conn = get_connection()
    try:
        update_plan(conn)
    finally:
        conn.close()
    try:   # today's locked plan first (an event today may change it), then the next session from it
        from core import today as today_plan
        today_plan.check()
    except Exception as e:
        logger.error(f"Re-checking today's plan failed: {e}", exc_info=True)
    invalidate()
    return refresh()


def refresh(morning: bool = False) -> str | None:
    """Re-decides the next session when it has gone stale without a new activity: none yet,
    older than MAX_AGE_HOURS, or - with `morning` - made before last night. A choice the
    athlete applied themselves is kept for a full MAX_AGE_HOURS even in the morning.
    Returns the new decision, or None when nothing needed (or could get) a new one.
    Blocking - call via asyncio.to_thread."""
    a = latest_activity()
    if not a:
        return None
    if a["next_session"] and a["next_session_at"]:
        age = datetime.now(timezone.utc) - a["next_session_at"]
        limit = MAX_AGE_HOURS if not morning or a["next_session_source"] == "athlete" else MORNING_MIN_AGE_HOURS
        try:
            same = session_line(a["next_session"]) == code_session()["line"]
        except Exception as e:
            logger.warning(f"Plan unavailable for the next-session check: {e}")
            same = True
        if age < timedelta(hours=limit) and same:
            return None
        if not same:
            logger.info(f"The plan's next session changed since {a['next_session_at']:%H:%M} - re-deciding.")
    logger.info(f"Next session stale after {a['external_id']} - re-deciding{' (morning)' if morning else ''}.")
    return get_or_decide(a, require_recent=False, redo=True)


def session_line(decision: str) -> str:
    """Just the session, without the (possibly private) reason - for public text."""
    m = re.search(r"session:\s*(.+)", decision, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return "\n".join(l for l in decision.splitlines() if not l.strip().lower().startswith("why")).strip()


def latest_activity() -> dict | None:
    rows = query("""
        SELECT external_id, name, type, start_time, moving_time_sec, next_session, next_session_at,
               next_session_source FROM activities
        WHERE superseded_by IS NULL ORDER BY start_time DESC LIMIT 1;
    """)
    return rows[0] if rows else None


def latest_decision() -> dict | None:
    """The decision after the most recent activity, if one was made and isn't stale - for the
    chat's context and the dashboard, so nothing silently contradicts it."""
    a = latest_activity()
    if not a or not a["next_session"] or a["next_session_at"] < _cutoff():
        return None
    return {"after_activity": f"{a['type']} '{a['name']}' {a['start_time']:%Y-%m-%d}",
            "after_activity_id": a["external_id"],
            "decided_at": a["next_session_at"].isoformat(timespec="minutes"),
            "decided_by": a["next_session_source"] or "coach",
            "decision": a["next_session"]}


def why_line(decision: str) -> str | None:
    m = re.search(r"why:\s*(.+)", decision, re.IGNORECASE | re.DOTALL)
    return " ".join(m.group(1).split()) if m else None


# --- Changes agreed in chat: propose, then the athlete applies or discards ---
# A change is a session for a DAY (moved, swapped or replaced). The coach only proposes it; Apply
# pins it to that day (core/availability.py "planned"), so the 7-day plan, the workouts, today's
# locked plan (core/today.check) and the next session all follow it - nothing else ever writes
# a session. A swap is two proposals of one chat turn, applied together.

PROPOSAL_MAX_AGE_HOURS = 24


class ProposalError(Exception):
    """A proposal that can't be applied (gone, already resolved, too old, or a day in the past)."""


def _local_today():
    from core.today import local_today
    return local_today()


def propose(turn_id: str, session: str, why: str = "", day=None, note: str = "",
            parts: list[dict] | None = None) -> dict:
    """Stores a pending session for `day` (default: the next training day). Changes nothing the
    athlete sees until apply_proposal(). Pending proposals of earlier turns are discarded - only
    the latest conversation's change counts; one turn may propose several days (a swap).
    `parts`: [{kind, text}] as the coach structured it (core/schedule.make_parts); without, the
    text is read now, so the Apply card shows how the plan will read it."""
    if day is not None and day < _local_today():
        raise ProposalError(f"{day} is in the past.")
    from core.schedule import make_parts, parts_text
    parts = parts or make_parts(session)
    session = parts_text(parts) if len(parts) > 1 else session
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE next_session_proposals SET status = 'discarded', resolved_at = now() "
                        "WHERE status = 'pending' AND turn_id <> %s;", (turn_id,))
            cur.execute("UPDATE next_session_proposals SET status = 'discarded', resolved_at = now() "
                        "WHERE status = 'pending' AND turn_id = %s AND day IS NOT DISTINCT FROM %s;", (turn_id, day))
            a = latest_activity()
            cur.execute("""
                INSERT INTO next_session_proposals (turn_id, after_activity_id, session, why, day, note, parts)
                VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id;
            """, (turn_id, a["external_id"] if a else "-", session.strip(), (why or "").strip() or None, day,
                  (note or "").strip() or None, json.dumps(parts)))
            pid = cur.fetchone()["id"]
        conn.commit()
    finally:
        conn.close()
    logger.info(f"Session change proposed (#{pid}, turn {turn_id}, {day or 'next training day'}): {session!r}")
    return {"id": pid, "session": session.strip(), "why": (why or "").strip() or None, "day": day, "parts": parts}


def _label(p: dict) -> str:
    """One proposed day, with how the plan reads it ("-> FTP ramp test + Gym - light"), so a
    misread shows before Apply."""
    from core.schedule import parts_label
    d = p.get("day")
    text = f"{d:%a %d.%m.}: {p['session']}" if d else f"Next session: {p['session']}"
    try:
        read = parts_label(p.get("parts") or make_parts_of(p["session"]))
    except Exception:
        read = None
    return f"{text}\n   → planned as: {read}" if read else text


def make_parts_of(session: str) -> list[dict]:
    from core.schedule import make_parts
    return make_parts(session)


def proposal_for_turn(turn_id: str) -> dict | None:
    """The pending change a chat turn made (all its days), for the front-end to show Apply/Discard:
    {id, session, why}. Apply/Discard on that id covers every day of the turn."""
    rows = query("""
        SELECT id, session, why, day, parts FROM next_session_proposals
        WHERE turn_id = %s AND status = 'pending' ORDER BY day NULLS FIRST, id;
    """, (turn_id,))
    if not rows:
        return None
    why = next((r["why"] for r in reversed(rows) if r["why"]), None)
    return {"id": rows[-1]["id"], "session": "\n".join(_label(r) for r in rows), "why": why,
            "days": [r["day"].isoformat() if r["day"] else None for r in rows]}


def _resolve(pid: int, status: str) -> dict:
    rows = query("SELECT * FROM next_session_proposals WHERE id = %s;", (pid,))
    if not rows:
        raise ProposalError("That proposal doesn't exist.")
    p = rows[0]
    if p["status"] != "pending":
        raise ProposalError(f"That proposal was already {p['status']}.")
    group = query("SELECT * FROM next_session_proposals WHERE turn_id = %s AND status = 'pending' "
                  "ORDER BY day NULLS FIRST, id;", (p["turn_id"],))
    if status == "applied":
        from core import availability
        if p["created_at"] < datetime.now(timezone.utc) - timedelta(hours=PROPOSAL_MAX_AGE_HOURS):
            raise ProposalError("That proposal is over a day old - ask the coach again.")
        today = _local_today()
        for g in group:
            day = g["day"] or date.fromisoformat(availability.context(today)["next_training_day"])
            if day < today:
                raise ProposalError(f"{day} is already past - ask the coach again.")
            # Applied for today itself: the athlete decided with today's readiness known, so the
            # session is done as written - no amber trim on top (2026-12-21: 3x10 asked for and
            # applied, still shown and pushed as the trimmed 2x10).
            availability.add("planned", day, 1, note=g["note"] or "agreed in chat", session=g["session"],
                             parts=g.get("parts"), as_is=day == today)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE next_session_proposals SET status = %s, resolved_at = now() "
                        "WHERE turn_id = %s AND status = 'pending';", (status, p["turn_id"]))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"Session change #{pid} {status}: " + "; ".join(_label(g) for g in group))
    if status == "applied":
        replan()                      # the week, today's locked plan and the next session
    return {"id": pid, "session": "\n".join(_label(g) for g in group), "why": p["why"], "status": status}


def apply_proposal(pid: int) -> dict:
    """Pins the proposed session(s) to their day(s): the plan, workouts and every channel follow."""
    return _resolve(pid, "applied")


def discard_proposal(pid: int) -> dict:
    return _resolve(pid, "discarded")
