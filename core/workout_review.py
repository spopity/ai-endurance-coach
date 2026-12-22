"""
"Last workout" note on the dashboard: how the most recent workout was executed against what was
planned for it, and how it fits the week, the block and the goals - or what to be aware of.

Private (unlike the Strava note, core/strava_notes.py): the head coach writes it with its full
context (readiness, block, progress, the athlete's feedback), so it may mention RPE, HR drift or
fatigue. It never names or changes the next session - that is the "Next training" card's job.

The facts come from code: the Strava note's facts block, what was planned (planned_for), the
athlete's RPE / legs and a few execution checks (checks()). The coach only interprets them, in
two lines: a verdict (good / note / watch) and one or two sentences.

Stored on the activity (review, review_level, review_at), made once: by the Strava note of the
activity (which posts a public rewording of it), by the Strava-notes timer, or by the dashboard
when it finds none. It is made again when the
athlete's RPE arrives after it (stale()), or on request.
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from core.api_log import trigger
from core.db import get_connection
from core.overview import query
from core.plan import RIDE_TYPES, RUN_TYPES, classify, run_kind

logger = logging.getLogger("AI_COACH_V1.workout_review")

NOT_WORKOUTS = ("Walk", "Hike")
MIN_MINUTES = 10
SETTLE_MINUTES = 15           # as the Strava note: Intervals.icu pairs the workout and computes compliance
MAX_AGE_DAYS = 2              # the timer only reviews fresh workouts (the dashboard reviews any)
RETRY_MINUTES = 60            # after a failed attempt the timer waits this long before trying again
LEVELS = ("good", "note", "watch")
NOT_COMPLETED_PCT = 80        # core/workouts.COMPLETED_PCT: under this the pushed workout wasn't done
MORE_THAN_PLANNED_PCT = 115
EASY_RIDE_MAX_IF = 0.75       # above this an endurance ride left Zone 2
DRIFT_PCT = 5                 # HR drift above this on a steady ride: heat, fatigue or fuelling
LONG_ENOUGH_FOR_DRIFT_MIN = 60
EASY_WORDS = re.compile(r"\b(easy|endurance|recovery|z2|zone 2|long ride|long run)\b", re.IGNORECASE)
NO_COMPLIANCE_WORDS = re.compile(r"\b(ramp test|ftp test|cs test|durability test)\b", re.IGNORECASE)

REVIEW_PROMPT = """Review my last workout for the dashboard's "Last workout" card - a quick private note, just for me.

{facts}

What was planned for it: {planned}

{context}

Checks from code (facts, not verdicts - weigh them yourself; an expected one, like a ramp test ending
below 100%, is fine):
{checks}

My feedback on it: {feedback}

Say (1) how it was executed against the plan - nailed it, did more, cut it short, too hard or too easy,
swapped - and (2) how it fits my current week, block and goals, or what I should be aware of (e.g. a sign
of fatigue, HR drift, an RPE that doesn't match the session). Interpret the numbers, don't repeat them.
Don't name, suggest or change the next session - the dashboard shows it right next to this note.
Verdict: "good" = done as planned and it fits; "note" = a small deviation worth knowing, nothing to change;
"watch" = something to act on or keep an eye on.
Plain text, no markdown. Answer exactly two lines:
Verdict: good|note|watch
Review: <one or two short sentences, at most 45 words>"""


def _execute(sql: str, params=()):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def latest_workout() -> dict | None:
    """The most recent training session (walks, hikes and very short outings aren't workouts),
    with its stored review and the athlete's feedback on it."""
    rows = query("""
        SELECT a.external_id, a.name, a.type, a.start_time, a.moving_time_sec, a.created_at, a.review, a.review_level,
               a.review_at, f.rpe, f.legs, f.answered_at AS feedback_at
        FROM activities a LEFT JOIN session_feedback f ON f.external_id = a.external_id
        WHERE a.superseded_by IS NULL AND a.type <> ALL(%s) AND COALESCE(a.moving_time_sec, 0) >= %s
        ORDER BY a.start_time DESC LIMIT 1;
    """, (list(NOT_WORKOUTS), MIN_MINUTES * 60))
    return rows[0] if rows else None


def stale(w: dict) -> bool:
    """No review yet, or the athlete's RPE / legs came in after it was written."""
    if not w.get("review") or not w.get("review_at"):
        return True
    return bool(w.get("feedback_at") and w["feedback_at"] > w["review_at"])


def settling(w: dict, now: datetime | None = None) -> bool:
    """Just imported: Intervals.icu may still be pairing it with the workout - review it a bit later."""
    now = now or datetime.now(timezone.utc)
    return bool(w.get("created_at") and w["created_at"] > now - timedelta(minutes=SETTLE_MINUTES))


def checks(a: dict, pushed: dict | None, rpe: int | None = None, legs: str | None = None) -> list[str]:
    """Execution checks computed in code, for the coach to weigh. `a`: core.strava_notes.load_activity;
    `pushed`: the paired Intervals.icu workout (core.workouts.match) or None."""
    out = []
    name = (pushed or {}).get("name") or ""
    c = (pushed or {}).get("compliance")
    if c is not None:
        if NO_COMPLIANCE_WORDS.search(name):
            out.append(f"{name}: a test - its compliance ({c:.0f}%) depends on where it ended, not on effort.")
        elif c < NOT_COMPLETED_PCT:
            out.append(f"Only {c:.0f}% of the pushed workout done (under {NOT_COMPLETED_PCT}% = not completed).")
        elif c >= MORE_THAN_PLANNED_PCT:
            out.append(f"{c:.0f}% of the pushed workout done - more than planned.")
        else:
            out.append(f"{c:.0f}% of the pushed workout done - as planned.")
    elif not pushed:
        out.append("Not done from a pushed workout - compare it with the planned session yourself.")

    kind = classify(a["type"], a.get("power_zones"), a.get("hr_zones"))
    minutes = (a.get("moving_time_sec") or 0) / 60
    planned_easy = bool(EASY_WORDS.search(name)) or (not pushed and kind == "endurance")
    if a["type"] in RIDE_TYPES:
        f = a.get("intensity_factor")
        if planned_easy and f is not None and f > EASY_RIDE_MAX_IF:
            out.append(f"IF {f:.2f} on an easy/endurance ride - above Zone 2 (IF up to ~{EASY_RIDE_MAX_IF}).")
        if planned_easy and kind in ("sst", "vo2"):
            out.append(f"Planned easy, but the power zones read as a {'sweet spot' if kind == 'sst' else 'VO2max'} session.")
        d = a.get("decoupling_pct")
        if d is not None and minutes >= LONG_ENOUGH_FOR_DRIFT_MIN and d > DRIFT_PCT:
            out.append(f"HR drift {d:.1f}% (over {DRIFT_PCT}%)" + (
                " on a steady ride: heat, fatigue or fuelling." if kind == "endurance"
                else " - intervals raise it, so judge it lightly on a quality session."))
    if a["type"] in RUN_TYPES and planned_easy and run_kind(a.get("hr_zones"), a.get("moving_time_sec")) == "quality":
        out.append("Planned as an easy run, but heart rate spent quality-run time in Z3+.")
    if rpe is not None and rpe >= 9 and not NO_COMPLIANCE_WORDS.search(name):
        out.append(f"RPE {rpe}/10 - very hard for a session that isn't a test.")
    if legs in ("heavy", "sore"):
        out.append(f"Legs felt {legs} afterwards.")
    return out


def test_checks(external_id: str) -> list[str]:
    """A fitness test's verdict from code (core/fitness_tests.py), so the review never calls a test good
    when it couldn't be used (18.12.2026: an invalid CS test was praised). The session is analysed now
    if it hasn't been yet - the review can come before the 30-min analysis sync."""
    from core import session_analysis
    if session_analysis.stored(external_id) is None:
        try:
            session_analysis.analyze(external_id)
        except Exception as e:
            logger.warning(f"Session analysis of {external_id} failed: {e}")
    out = []
    for t in query("SELECT kind, valid, result, reason FROM fitness_tests WHERE external_id = %s;", (external_id,)):
        name = {"cs": "CS test", "ramp": "Ramp test", "ftp20": "FTP test", "durability": "Durability test"}.get(
            t["kind"], t["kind"])
        if t["valid"]:
            out.append(f"{name}: usable - result {json.dumps(t['result'])}.")
        else:
            out.append(f"{name}: NOT usable, so it gives no new number - {t['reason']}. Say so plainly; never "
                       "call the test good or say it set new zones.")
    return out


def parse(answer: str) -> tuple[str, str] | None:
    """(level, text) from the coach's two lines, or None when it didn't answer in that shape."""
    m = re.search(r"review:\s*(.+)", answer, re.IGNORECASE | re.DOTALL)
    text = " ".join(m.group(1).split()) if m else None
    if not text:
        return None
    lv = re.search(r"verdict:\s*\**\s*(good|note|watch)", answer, re.IGNORECASE)
    return (lv.group(1).lower() if lv else "note"), text.strip("* ")


def review(external_id: str) -> dict | None:
    """Writes (or rewrites) the review of activity `external_id` and stores it. Returns
    {level, text}, or None when the coach couldn't be reached. Blocking - call via asyncio.to_thread."""
    from core.chat import ask_supervisor_sync   # lazy: core.chat imports the whole agent graph
    from core.strava_notes import _pushed_workout, build_facts, load_activity, planned_for, same_day_line

    a = load_activity(external_id)
    if not a:
        return None
    fb = query("SELECT rpe, legs FROM session_feedback WHERE external_id = %s;", (external_id,))
    rpe, legs = (fb[0]["rpe"], fb[0]["legs"]) if fb else (None, None)
    facts, context = build_facts(a)
    if line := same_day_line(a):
        context += "\n" + line
    pushed = _pushed_workout(a)
    feedback = ", ".join(x for x in (rpe is not None and f"RPE {rpe}/10", legs and f"legs {legs}") if x) or "none given"
    prompt = REVIEW_PROMPT.format(
        facts=facts, context=context, feedback=feedback,
        planned=planned_for(a, hint=False) or "nothing specific - a bonus session; judge it on its own and by the week",
        checks="\n".join(f"- {c}" for c in checks(a, pushed, rpe, legs) + test_checks(external_id)) or "- none")
    try:
        with trigger("workout_review"):
            _, answer = ask_supervisor_sync(prompt, agent="ai_coach")
    except Exception as e:
        logger.error(f"Workout review for {external_id} failed: {e}", exc_info=True)
        answer = None
    parsed = parse(answer or "")
    if not parsed:
        if answer:
            logger.warning(f"Workout review for {external_id}: unexpected answer {answer!r}")
        # Marks the attempt (the review itself stays as it was), so the timer backs off.
        _execute("UPDATE activities SET review_at = now() WHERE external_id = %s AND superseded_by IS NULL "
                 "AND review IS NULL;", (external_id,))
        return None
    level, text = parsed
    _execute("UPDATE activities SET review = %s, review_level = %s, review_at = now() "
             "WHERE external_id = %s AND superseded_by IS NULL;", (text, level, external_id))
    logger.info(f"Workout review for {external_id} ({level}): {text!r}")
    return {"level": level, "text": text}


def for_activity(external_id: str) -> dict | None:
    """The review of `external_id` ({level, text}): the stored one while current, else written now.
    Used by the Strava note (core/strava_notes.py), which posts a public version of it."""
    rows = query("""
        SELECT a.review, a.review_level, a.review_at, f.answered_at AS feedback_at
        FROM activities a LEFT JOIN session_feedback f ON f.external_id = a.external_id
        WHERE a.external_id = %s AND a.superseded_by IS NULL;
    """, (external_id,))
    if rows and not stale(rows[0]):
        return {"level": rows[0]["review_level"] or "note", "text": rows[0]["review"]}
    return review(external_id)


def ensure_latest() -> dict | None:
    """Reviews the latest workout if it has no current review (Strava-notes timer, after a new activity)."""
    w = latest_workout()
    if not w or not stale(w) or settling(w):
        return None
    now = datetime.now(timezone.utc)
    if w["start_time"] < now - timedelta(days=MAX_AGE_DAYS):
        return None
    if not w["review"] and w["review_at"] and w["review_at"] > now - timedelta(minutes=RETRY_MINUTES):
        return None   # failed recently
    return review(w["external_id"])


def payload(w: dict | None = None) -> dict:
    """The dashboard card: the latest workout and its review (null while there is none)."""
    w = w if w is not None else latest_workout()
    if not w:
        return {"activity": None, "review": None, "stale": False, "settling": False}
    return {
        "activity": {"id": w["external_id"], "name": w["name"], "type": w["type"],
                     "start_time": w["start_time"].isoformat(timespec="minutes"),
                     "moving_time_sec": w["moving_time_sec"], "rpe": w["rpe"], "legs": w["legs"]},
        "review": {"level": w["review_level"] or "note", "text": w["review"],
                   "at": w["review_at"].isoformat(timespec="minutes")} if w["review"] else None,
        "stale": stale(w),
        "settling": settling(w),
        "pro": _pro(w["external_id"]),
    }


def _pro(external_id: str) -> list[dict]:
    """The session's numbers beyond time and distance (core/knowledge.for_activity)."""
    from core import knowledge
    try:
        return knowledge.for_activity(external_id)
    except Exception:
        logger.warning("Pro numbers for the last workout failed", exc_info=True)
        return []
