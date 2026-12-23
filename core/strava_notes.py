"""
Coach notes in Strava activity descriptions: a facts block computed in code
(session type, intervals, power/load, fitness change - nothing about the plan week) plus the
coach's comment, appended below the athlete's own description.

The comment is the dashboard's "Last workout" review (core/workout_review.py: how the session was
executed against its plan and how it fits the training), reworded by Gemini for the public and a bit funny:
Strava descriptions are seen by everyone who can see the activity, so it never includes RPE, how
the legs felt, wellness, readiness, injury, illness, body-weight or FTP-test information. Without
a review (walks, hikes, the coach unreachable) Gemini writes a comment of the same kind from the
facts (write_comment). It never says what comes next - that lives on the dashboard and Telegram.

The posted text is stored in activities.strava_note, so a re-post replaces exactly
that part of the description and nothing the athlete wrote. A description containing
#nocoach is left alone.
"""
import logging
import re
from datetime import date, timedelta, timezone
from zoneinfo import ZoneInfo

from core import strava
from core.api_log import trigger
from core.db import get_connection
from core.llm import write_text
from core.overview import query
from core.focus import get_focus
from core.next_session import get_or_decide, session_line
from core.gym import gym_focus
from core.nutrition import without_fuel
from core.plan import run_kind, RIDE_TYPES, RUN_TYPES, classify
from core.readiness import current_readiness

logger = logging.getLogger("AI_COACH_V1.strava_notes")
LOCAL_TZ = ZoneInfo("Europe/Bratislava")
NOT_TRAINING = {"Walk", "Hike"}   # no plan to compare with - a bonus outing

MIN_MINUTES = 20          # any sport type gets a note, but not 5-min warm-up walks
MAX_AGE_DAYS = 2           # only fresh activities get a note automatically
MATCH_WINDOW_SEC = 120     # Strava vs Intervals.icu start time
OPT_OUT_TAG = "#nocoach"
# Wait after import so Intervals.icu has recomputed fitness/fatigue.
SETTLE_MINUTES = 15
SIGNATURE = "— AI Coach"

KIND_LABELS = {"endurance": "Endurance", "sst": "Sweet spot", "vo2": "VO2max", "run": "Run", "weights": "Weights"}
RECOVERY_IF = 0.55  # Coggan active recovery: below 55% of FTP

COMMENT_PROMPT = """You are a sharp, funny endurance coach writing 2-3 short sentences (max 60 words) under a workout on
Strava, for the athlete and their followers. Do two things:
1. Say how it was executed against what was planned for this session (below): nailed it, did more, cut it short,
   swapped it for something else, or a bonus session nobody asked for. Be honest - a session cut short is not "crushed".
2. Say what the session did for the body and how it fits the training, specific to this session.{nerd}
Make it genuinely funny: dry wit, a light pun or a playful comparison is welcome; tease the session or the effort,
never the athlete. No hype, no clichés like "beast mode". Do NOT say what
comes next or suggest a next session. Never mention session counts.
Plain text only - no markdown, no hashtags, no emojis, no greeting, no sign-off. Use only facts given below; don't
repeat the numbers already in the facts block. The activity name is just the athlete's own title - don't treat it
as a description (except for gym sessions: there it names the muscles worked, see "Gym session" below - never
claim a gym session trained the legs or helps cycling/running power unless it says legs were worked). Never mention HRV, sleep, fatigue scores, readiness, injuries, illness, body weight or FTP tests.

Facts block (already shown above your text):
{facts}

What was planned for this session: {planned}

More context:
{context}{private}{athlete_notes}"""

WRITER_SYSTEM = ("You write the short, public coach comment for a Strava activity description. "
                 "Answer with the comment text only.")

PRIVATE = """

PRIVATE - shapes your tone, never mention it or its reasons:
Athlete readiness: {readiness}."""

ATHLETE_NOTES = """

The athlete's own notes about this session - build your text around them (they become public through your
text, so still never mention health, illness, injuries or body weight; turn those into neutral wording like
"a tough day"):
{notes}"""


def _execute(sql: str, params=()):
    """Write helper (core.overview.query is read-only: it never commits)."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _fmt_int(v) -> str:
    return f"{v:,.0f}" if v is not None else "?"


def _pace(sec_per_km) -> str | None:
    if not sec_per_km:
        return None
    m, s = divmod(round(sec_per_km), 60)
    return f"{m}:{s:02d}/km"


def load_activity(external_id: str) -> dict | None:
    rows = query("""
        SELECT id, external_id, name, type, start_time, moving_time_sec, distance_m, training_load,
               normalized_power_w, avg_power_w, intensity_factor, avg_hr, decoupling_pct,
               strava_id, strava_note, strava_note_at, strava_note_context,
               raw_payload->'icu_zone_times' AS power_zones, raw_payload->'icu_hr_zone_times' AS hr_zones,
               raw_payload->'interval_summary' AS interval_summary, raw_payload->'icu_achievements' AS achievements,
               raw_payload->>'icu_joules' AS joules,
               COALESCE(raw_payload->>'average_weather_temp', raw_payload->>'average_temp') AS temp_c,
               raw_payload->>'paired_event_id' AS paired_event_id, raw_payload->>'compliance' AS compliance
        FROM activities WHERE external_id = %s AND superseded_by IS NULL;
    """, (external_id,))
    return rows[0] if rows else None


def pending_activities() -> list[dict]:
    """Fresh activities (any type) that haven't had a note posted (or skipped) yet, oldest first - and fresh
    notes posted with the facts only (no model reachable then), so the comment is added when one is."""
    rows = query("""
        SELECT external_id FROM activities
        WHERE superseded_by IS NULL
          AND (strava_note_at IS NULL                                  -- not posted yet
               OR (strava_note IS NOT NULL AND strava_note NOT LIKE E'%%\n\n%%'))  -- posted without the comment
          AND moving_time_sec >= %s AND start_time >= now() - %s * interval '1 day'
          AND created_at <= now() - %s * interval '1 minute'
        ORDER BY start_time;
    """, (MIN_MINUTES * 60, MAX_AGE_DAYS, SETTLE_MINUTES))
    return [load_activity(r["external_id"]) for r in rows]


def build_facts(a: dict) -> tuple[str, str]:
    """(facts block shown on Strava, extra context for the comment)."""
    kind = classify(a["type"], a["power_zones"], a["hr_zones"])
    day = a["start_time"].date()
    label = KIND_LABELS.get(kind) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", a["type"])  # "AlpineSki" -> "Alpine Ski"
    if kind == "endurance" and a["intensity_factor"] is not None and a["intensity_factor"] < RECOVERY_IF:
        label = "Recovery"
    planned = _pushed_workout(a)
    if planned and planned.get("completed") and planned.get("name") and a["type"] in RIDE_TYPES:
        label = plan_label(planned["name"])   # done from a pushed workout: it is what was planned
    if a["type"] in RUN_TYPES:
        label, detail = run_target(a["hr_zones"], a["moving_time_sec"], planned)
        first = [f"🎯 {label}"] + ([detail] if detail else [])
    else:
        first = [f"🎯 {label}"]
        intervals = [s for s in (a["interval_summary"] or []) if s]
        if intervals:
            first.append(re.sub(r"(\d)w\b", r"\1 W", " + ".join(intervals[:2])))  # Intervals.icu writes "261w"
    lines = [" · ".join(first)]

    hours = (a["moving_time_sec"] or 0) / 3600
    minutes = round((a["moving_time_sec"] or 0) / 60)
    stats = [f"{minutes // 60}h{minutes % 60:02d}" if minutes >= 60 else f"{minutes} min"]
    if a["distance_m"]:
        stats.append(f"{a['distance_m'] / 1000:.1f} km")
    if a["type"] in RIDE_TYPES and a["normalized_power_w"]:
        stats.append(f"NP {a['normalized_power_w']:.0f} W")
        if a["intensity_factor"]:
            stats.append(f"IF {a['intensity_factor']:.2f}")
    elif a["type"] in RUN_TYPES and a["distance_m"] and a["moving_time_sec"]:
        stats.append(_pace(a["moving_time_sec"] / (a["distance_m"] / 1000)))
    if a["training_load"] is not None:
        stats.append(f"TSS {a['training_load']:.0f}")
    if a["joules"]:
        stats.append(f"{_fmt_int(float(a['joules']) / 1000)} kJ")
    if a["temp_c"]:
        stats.append(f"{float(a['temp_c']):.0f} °C")
    lines.append("⚡ " + " · ".join(stats))
    if pro := pro_line(a["external_id"]):
        lines.append(pro)

    ctl = query("SELECT day, ctl FROM daily_metrics WHERE day IN (%s, %s) AND ctl IS NOT NULL;",
                (day - timedelta(days=1), day))
    by_day = {r["day"]: r["ctl"] for r in ctl}
    if day in by_day and (day - timedelta(days=1)) in by_day:
        lines.append(f"📈 Fitness {by_day[day - timedelta(days=1)]:.1f} → {by_day[day]:.1f}")

    if planned and planned["compliance"] is not None:
        lines.append(f"📋 Plan: {re.sub(r' [(]AI coach[)]$', '', planned['name'] or '')} · "
                     f"{planned['compliance']:.0f}% done")

    for ach in (a["achievements"] or [])[:2] if isinstance(a["achievements"], list) else []:
        if ach.get("message"):
            lines.append(f"🏆 {ach['message']}")

    context = [f"Activity: {a['type']} '{a['name']}' on {day:%A %Y-%m-%d}."]
    if gym := gym_focus(a["type"], a["name"]):
        context.append(f"Gym session: {gym}.")
    if a["decoupling_pct"] is not None and hours >= 1:
        d = a["decoupling_pct"]
        context.append(f"HR drift (decoupling) {d:.1f}%: " + (
            "likely HR sensor glitch" if d < -5 else "good aerobic durability" if d <= 5
            else "notable - heat, fatigue or fuelling"))
    context.append(f"Training focus: {get_focus()['short']}.")
    return "\n".join(lines), "\n".join(context)


def _clock(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 60}m{sec % 60:02d}s" if sec % 60 else f"{sec // 60}m"


def plan_label(name: str) -> str:
    """"Threshold run 3x7 min (AI coach)" -> "Threshold run"; "Long ride 125 min + 2x10 SS" -> "Long ride"."""
    name = re.sub(r" [(]AI coach[)]$", "", name)
    return re.sub(r"\s+\d+\s*x.*$|\s+\d+\s*min.*$", "", name).strip() or name


def run_target(hr_zones, moving_sec, planned: dict | None) -> tuple[str, str | None]:
    """(label, detail) of the 🎯 line for a run. Intervals.icu's automatic interval detection
    misses heart-rate reps on runs (it found "1x 6m24s 125bpm" in a 3x7 min threshold run), so
    runs show the time actually spent in the hard HR zones instead - or the easy share. The label
    is the planned session type when the run was done from a pushed workout (>= 80%)."""
    zones = [float(x or 0) for x in (hr_zones or [])]
    total = sum(zones)
    if planned and planned.get("completed") and planned.get("name"):
        label = plan_label(planned["name"])
    else:
        label = {"quality": "Quality run", "long": "Long run", "easy": "Easy run"}[run_kind(zones, moving_sec)]
    hard = [f"{_clock(sec)} Z{i + 1}" for i, sec in enumerate(zones) if i >= 2 and sec >= 60]
    if hard:
        return label, " + ".join(reversed(hard)) + " HR"
    if total:
        return label, f"{round(100 * sum(zones[:2]) / total)}% in Z1-2 HR"
    return label, None


def _readiness() -> str:
    try:
        r = current_readiness()
        return f"{r['level'].upper()} - {r['verdict']}"
    except Exception as e:
        logger.warning(f"Readiness unavailable: {e}")
        return "unknown"


def _pushed_workout(a: dict) -> dict | None:
    """The workout pushed to Intervals.icu that this activity was paired with (core/workouts.py)."""
    if not a.get("paired_event_id"):
        return None
    try:
        from core import workouts
        return workouts.match(a["paired_event_id"], a.get("compliance"))
    except Exception as e:
        logger.warning(f"Pushed workout lookup failed: {e}")
        return None


def planned_for(a: dict, hint: bool = True) -> str | None:
    """What was planned for activity `a`: the workout pushed to Intervals.icu it was paired with
    (with the compliance), else the session pinned to its day, else the next session the coach had
    decided after the previous activity (the one standing when the athlete trained).
    `hint`: add the Strava note's tone hint for an uncompleted workout."""
    from core import availability  # lazy: keeps this module light for the dashboard import
    pushed = _pushed_workout(a)
    if pushed:   # the exact workout on Intervals.icu, and how much of it was done
        done = f" Intervals.icu compliance: {pushed['compliance']:.0f}%." if pushed["compliance"] is not None else ""
        return (f"{pushed['name']} (pushed to the watch). Steps:\n{without_fuel(pushed['description'])}\n{done}"
                + (" Under 80% means the planned session wasn't completed - say so honestly, with humour."
                   if hint else ""))
    day = a["start_time"].astimezone(LOCAL_TZ).date()
    try:
        pin = availability.planned_session(day, include_past=True)
    except Exception as e:
        logger.warning(f"Availability unavailable for the plan comparison: {e}")
        pin = None
    if pin:
        return pin["session"]
    if a["type"] in NOT_TRAINING:
        return None
    # The decision standing when the day started: after the last activity of an EARLIER day (a second
    # session on the same day was part of that plan, not of the decision made after the first one).
    rows = query("""
        SELECT next_session FROM activities
        WHERE superseded_by IS NULL AND next_session IS NOT NULL
          AND (start_time AT TIME ZONE %s)::date < %s AND start_time >= %s - interval '4 days'
        ORDER BY start_time DESC LIMIT 1;
    """, (str(LOCAL_TZ), day, a["start_time"]))
    return session_line(rows[0]["next_session"]) if rows else None


# The numbers coaches look at beyond time, distance and speed (core/knowledge.py, the dashboard's
# Knowledge page), public-safe: nothing that reveals weight, FTP tests or readiness (2026-12-22).
PRO_LABELS = {"HR drift": "HR drift", "EF": "EF", "Carbs burned": "carbs burned", "GAP": "GAP",
              "Cadence": "", "Step": "step", "Easy / mid / hard": "easy/mid/hard"}


def pro_line(external_id: str) -> str | None:
    """'🔬 HR drift +6.1% · EF 1.50 · hard part after 1,489 kJ, fade -0.2% · 139 g/h carbs burned · 90/5/5
    easy/mid/hard' - None when the activity has none of them."""
    from core import knowledge
    try:
        n = {x["label"]: x["value"] for x in knowledge.for_activity(external_id)}
    except Exception as e:
        logger.warning(f"Pro numbers for the Strava note failed: {e}")
        return None
    parts = [f"HR drift {n['HR drift']}" if "HR drift" in n else None, f"EF {n['EF']}" if "EF" in n else None]
    if "Hard part after" in n:
        parts.append(f"hard part after {n['Hard part after']}"
                     + (f", fade {n['Interval fade']}" if "Interval fade" in n else ""))
    elif "Interval fade" in n:
        parts.append(f"interval fade {n['Interval fade']}")
    parts += [f"GAP {n['GAP']}" if "GAP" in n else None,
              n["Cadence"] if "Cadence" in n and "GAP" in n else None,   # runs: spm; rides: rpm isn't news
              f"{n['Step']} step" if "Step" in n else None,
              f"{n['Carbs burned']} carbs burned" if "Carbs burned" in n else None,
              f"{n['Easy / mid / hard'].rstrip('%')} easy/mid/hard" if "Easy / mid / hard" in n else None]
    parts = [p for p in parts if p]
    return "🔬 " + " · ".join(parts) if parts else None


NERD_LABEL = "Behind the numbers:"

NERD = """
3. If the facts block has a 🔬 line, end with ONE more short sentence (max 25 words, on top of the limit above)
   starting "Behind the numbers:" that explains, with a wink, what one of the 🔬 numbers says about this session - e.g. what
   the HR drift, the kJ before the hard part, the carbs burned or the easy/mid/hard split mean. Here you may use the
   number you explain. Get the physiology right: HR drift under 5% = aerobically solid, over 8% = fading; fade near 0
   = well paced; carbs burned per hour is what the ride used, not what was eaten."""


PUBLIC_PROMPT = """Below is a coach's private note to an athlete about their last workout. Reword it for the public
Strava description of that workout, seen by the athlete's followers. Keep its meaning and verdict (nailed it, did
more, cut it short...) and what it says about the training, written to the athlete - 2-3 short sentences, at most
60 words. Make it a bit funny, as a sharp, funny endurance coach would: dry wit, a light pun or a playful comparison
is welcome; tease the session or the effort, never the athlete. No hype, no clichés like "beast mode". Honest: a
session cut short is not "crushed".

Remove or turn into neutral wording ("it felt controlled", "a tough day") everything confidential: RPE or how hard it
felt as a number, how the legs felt, HRV, sleep, resting heart rate, readiness, fatigue or recovery scores, illness,
injuries, pain, body weight, FTP tests or FTP values. HR drift, power, pace and the session's purpose are fine.
Don't add new claims, don't say what comes next, and don't repeat numbers already in the facts block.
Plain text only - no markdown, no hashtags, no emojis, no greeting, no sign-off.{nerd}{athlete_notes}

Facts block (shown above your text):
{facts}

The coach's private note:
{review}

Answer with the public text only."""


def _nerd(facts: str, public: bool = False) -> str:
    """The "Behind the numbers" instruction, when the facts have pro numbers to explain."""
    if "🔬" not in facts:
        return ""
    if public:   # this prompt has no numbered list: the same rule as a paragraph
        return "\n" + NERD.replace("\n3. If", "\nIf").replace("\n   ", "\n")
    return NERD


def _tidy(content: str) -> str | None:
    """One paragraph; the "Behind the numbers" sentence on a line of its own."""
    text = " ".join(content.split())
    return re.sub(rf"\s*{re.escape(NERD_LABEL)}\s*", f"\n{NERD_LABEL} ", text, count=1) or None


def public_comment(review: str, facts: str, notes: str | None = None) -> str | None:
    """The coach's private review (core/workout_review.py), reworded for the public Strava description."""
    try:
        extra = ATHLETE_NOTES.format(notes=notes.strip()) if notes and notes.strip() else ""
        content = write_text("strava_note_writer", PUBLIC_PROMPT.format(
            review=review, facts=facts, athlete_notes=extra, nerd=_nerd(facts, public=True)), 0.6, WRITER_SYSTEM)
        return _tidy(content)
    except Exception as e:
        logger.warning(f"Public rewording of the review failed: {e}")
        return None


def write_comment(facts: str, context: str, notes: str | None = None, planned: str | None = None) -> str | None:
    try:
        extra = ATHLETE_NOTES.format(notes=notes.strip()) if notes and notes.strip() else ""
        content = write_text("strava_note_writer", COMMENT_PROMPT.format(
            facts=facts, context=context, athlete_notes=extra, private=PRIVATE.format(readiness=_readiness()),
            planned=planned or "nothing specific was planned - treat it as a bonus session and judge it on its own",
            nerd=_nerd(facts)), 0.6, WRITER_SYSTEM)
        return _tidy(content)
    except Exception as e:
        logger.warning(f"Comment failed (Gemini and Claude), posting facts only - retried later: {e}")
        return None


def has_comment(note: str | None) -> bool:
    """The facts block has no blank line; the coach's comment follows one."""
    return bool(note) and "\n\n" in note


def same_day_line(a: dict) -> str | None:
    """The other activities of `a`'s local day, as a context line (they belong to the same plan)."""
    same_day = query("""
        SELECT type, name, moving_time_sec FROM activities
        WHERE superseded_by IS NULL AND external_id <> %s
          AND (start_time AT TIME ZONE %s)::date = (%s AT TIME ZONE %s)::date ORDER BY start_time;
    """, (a["external_id"], str(LOCAL_TZ), a["start_time"], str(LOCAL_TZ)))
    if not same_day:
        return None
    return "Also done the same day (part of the same plan - don't say it was skipped): " + "; ".join(
        f"{r['type']} '{r['name']}' {round((r['moving_time_sec'] or 0) / 60)} min" for r in same_day) + "."


def build_note(a: dict, notes: str | None = None) -> str:
    """`notes`: the athlete's extra context for the comment (falls back to what they gave last time)."""
    with trigger("strava_note"):
        facts, context = build_facts(a)
        planned = planned_for(a)
        if line := same_day_line(a):
            context += "\n" + line
        # Still decided here (the timer runs right after a new activity), so Telegram and the dashboard
        # have it - but the note no longer says what comes next.
        get_or_decide(a)
        notes = notes if notes is not None else a.get("strava_note_context")
        comment = None
        if a["type"] not in NOT_TRAINING:   # the dashboard's review, reworded for the public
            from core import workout_review
            review = workout_review.for_activity(a["external_id"])
            if review:
                comment = public_comment(review["text"], facts, notes)
        if not comment:
            comment = write_comment(facts, context, notes, planned)
    return "\n".join([facts, "", comment, SIGNATURE] if comment else [facts, SIGNATURE])


def merge_description(current: str | None, previous_note: str | None, note: str) -> str:
    """The athlete's own text, then our note. A previous note of ours is replaced, nothing else."""
    text = (current or "").replace("\r\n", "\n")
    if previous_note and previous_note in text:
        text = text.replace(previous_note, "")
    text = text.strip()
    return f"{text}\n\n{note}" if text else note


def find_strava_id(a: dict, token: str) -> str | None:
    if a["strava_id"]:
        return a["strava_id"]
    start = a["start_time"].astimezone(timezone.utc)
    candidates = strava.fetch_activities(token, after=start - timedelta(hours=1))
    best = min(candidates, key=lambda s: abs(strava.utc_ts(s["start_date"]) - start.timestamp()), default=None)
    if best and abs(strava.utc_ts(best["start_date"]) - start.timestamp()) <= MATCH_WINDOW_SEC:
        _execute("UPDATE activities SET strava_id = %s WHERE id = %s;", (str(best["id"]), a["id"]))
        return str(best["id"])
    return None


def publish_note(a: dict, note: str, token: str, notes: str | None = None) -> str:
    """Writes `note` (as previewed) into the activity's Strava description. Returns the Strava id.
    Used for manual (re)posts, which override #nocoach - the athlete asked for it explicitly."""
    strava_id = find_strava_id(a, token)
    if not strava_id:
        raise RuntimeError("This activity isn't on Strava yet (or couldn't be matched by start time).")
    current = strava.get_activity(token, strava_id).get("description")
    strava.update_activity(token, strava_id, description=merge_description(current, a["strava_note"], note))
    _execute("UPDATE activities SET strava_note = %s, strava_note_at = now(), strava_note_context = %s WHERE id = %s;",
             (note, (notes or None) if notes is not None else a.get("strava_note_context"), a["id"]))
    return strava_id


def post_note(a: dict, token: str, dry_run: bool = False) -> str:
    """Automatic posting (timer): builds and posts the note, honouring #nocoach. Returns a one-line status."""
    strava_id = find_strava_id(a, token)
    if not strava_id:
        return f"{a['external_id']}: not on Strava yet - will retry"
    current = strava.get_activity(token, strava_id).get("description")
    if current and OPT_OUT_TAG in current:
        if not dry_run:
            _execute("UPDATE activities SET strava_note_at = now() WHERE id = %s;", (a["id"],))
        return f"{a['external_id']}: {OPT_OUT_TAG} - skipped"

    note = build_note(a)
    if a["strava_note"] and not has_comment(note):
        return f"{a['external_id']}: still no comment (no model reachable) - will retry"
    if dry_run:
        return (f"{a['external_id']} -> Strava {strava_id} (dry run). New description:\n"
                f"{merge_description(current, a['strava_note'], note)}")
    publish_note(a, note, token)
    return f"{a['external_id']} -> Strava {strava_id}: note posted"


def strava_url(strava_id: str | None) -> str | None:
    return f"https://www.strava.com/activities/{strava_id}" if strava_id else None


def find_noteable(on_day: date | None = None) -> dict | None:
    """The latest activity (any type or length), optionally on a given day - the default target of a manual push."""
    rows = query(f"""
        SELECT external_id FROM activities
        WHERE superseded_by IS NULL {"AND start_time::date = %s" if on_day else ""}
        ORDER BY start_time DESC LIMIT 1;
    """, (on_day,) if on_day else ())
    return load_activity(rows[0]["external_id"]) if rows else None


def require_write_scope():
    if "activity:write" not in strava.granted_scopes():
        raise RuntimeError("Strava token lacks activity:write - re-run ingest/strava_auth.py.")


def post_pending(dry_run: bool = False) -> list[str]:
    acts = [a for a in pending_activities() if a]
    if not acts:
        return []
    if not dry_run:
        require_write_scope()
    token = strava.access_token()
    results = []
    for a in acts:
        try:
            results.append(post_note(a, token, dry_run))
        except Exception as e:
            logger.error(f"Strava note for {a['external_id']} failed: {e}", exc_info=True)
            results.append(f"{a['external_id']}: failed - {e}")
    return results

