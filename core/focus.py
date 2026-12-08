"""
Training focus, switched from the dashboard: 'cycling' (default - peak for cycling,
maximise FTP, running is maintenance) or 'dual' (winter dual-sport - cycling and
running both primary). The stored training_blocks plan stays untouched; dual mode
is applied on top of it when the plan is read (session mix + run focus), so
switching back restores the cycling plan exactly.

A change can be scheduled (2026-12-08: dual-sport until mid-January, then bike priority from Monday
18 Jan 2027): `next` = {mode, from} in the same setting. get_focus(day) gives the focus on that day,
so the 7-day plan and the 8-week view lay out each week with the focus it will have; the coach's
text names the coming change. set_focus() (the dashboard switch) keeps a schedule that is still ahead.
"""
import json
from datetime import date

from core.db import get_connection

DEFAULT = "cycling"

MODES = {
    "cycling": {
        "label": "Cycling focus",
        "primary_goal": "Peak for cycling by maximizing FTP growth through properly periodized training.",
        "secondary_goal": "Maintain baseline running fitness and structural strength.",
        "running_rule": (
            "**Running Volume (bike priority):** Running is strictly for maintenance (run base and bone health): "
            "limit running suggestions to a maximum of one easy run per week (about 5 km / 30 min). If a run has "
            "already been completed in the last 7 days, do not prescribe another."
        ),
        "short": "cycling first (maximise FTP); running is maintenance only",
    },
    "dual": {
        "label": "Dual-sport (bike + run)",
        "primary_goal": (
            "Dual-sport winter block: build cycling AND running fitness together, both sports are equally "
            "important. Keep FTP-supporting bike work (sweet spot/threshold) but at slightly lower bike volume."
        ),
        "secondary_goal": "Structural strength to support the higher running load (injury prevention).",
        "running_rule": (
            "**Dual-Sport Week (CRITICAL):** Running and cycling are both primary, and the week is built to "
            "IMPROVE both, not maintain them. The week holds 2-3 runs, 3-4 rides and 2-3 gym sessions - never more "
            "than 3 runs; `sessions_planned` has the exact mix for this week. How the week is built:\n"
            "    - **Hard days hard, easy days easy:** at most 3 quality sessions a week across both sports (bike "
            "quality, run quality, and in some Build weeks a second bike quality), never on consecutive days; every "
            "other session is truly easy (Zone 1-2, conversational). Never a hard run the day after a hard ride or a "
            "leg gym session (title names legs; other gym sessions don't count), or vice versa.\n"
            "    - **Runs:** one long easy run (60-90 min, at most ~30% of the week's running), one quality run in "
            "Build / race prep (tempo or threshold by heart rate, or hill repeats; in Base only strides or short hill "
            "sprints inside an easy run), the third run easy. Grow weekly run volume by at most ~10% a week. In a "
            "deload week: 2 easy runs, long run shortened.\n"
            "    - **Rides:** the bike quality session(s) the plan's focus names, one long Zone 2 ride (2-3 h, the "
            "main aerobic driver), the rest easy endurance rides.\n"
            "    - **Gym:** heavy leg strength (squat/deadlift/lunge pattern, 3-4 sets of 4-8 reps) goes on a hard "
            "day, after that day's quality session and ideally 6+ h later - keeping easy days easy and never "
            "landing the day before a quality session. The second gym session is upper body/core or light full "
            "body on an easy day; a third (Base weeks) is a short core/mobility session. Deload: 2 light sessions.\n"
            "    - **Typical week** (shift it around availability, keep the order of hard and easy): Mon rest or "
            "easy spin + upper/core gym; Tue bike quality + heavy legs gym later; Wed easy run with strides; Thu "
            "easy endurance ride; Fri run quality (Build) or easy run; Sat long ride; Sun long easy run. Long ride "
            "and long run back to back at the weekend train fatigue resistance.\n"
            "    - **Progression:** from one loading week to the next, add 10-15 min to the long ride or long run, or "
            "one rep / a few minutes to the main set of a quality session - one change at a time.\n"
            "    - **Week running short:** keep the bike quality, the run quality, the long ride and the long run; "
            "drop an easy ride first, then the third gym session."
        ),
        "short": "dual-sport: cycling and running are both primary goals this winter (2-3 runs, 3-4 rides, 2-3 gym a week)",
    },
}

# Dual-sport session mix (2-3 runs, 3-4 rides, 2-3 gym): deload weeks at the bottom of each range,
# loading weeks at the top. Bike quality sessions come from the cycling plan, at most 2, so with the
# quality run a week never holds more than 3 hard sessions.
DUAL_RIDES, DUAL_RIDES_DELOAD = 4, 3
DUAL_RUNS, DUAL_RUNS_DELOAD = 3, 2
DUAL_GYM_BASE, DUAL_GYM, DUAL_GYM_DELOAD = 3, 2, 2   # heavy strength is a Base emphasis, maintained in Build
MAX_BIKE_QUALITY = 2
CYCLING_GYM_MAX = 2   # the athlete's choice (2026-12-08): 2 gym a week in the cycling focus too (heavy legs + upper/core)

RUN_FOCUS = {
    False: " Run: one quality run (tempo/threshold by HR or hill repeats), one long easy run, one easy run."
           " Gym: heavy legs on a hard day, upper body/core on an easy day.",
    True: " Run: 2 easy runs, long run shortened. Gym: 2 light sessions.",
}
# Early base (see core/periodization.py): no run intensity yet either.
RUN_FOCUS_BASE = (" Run: easy and conversational - one long easy run, strides or short hill sprints at most."
                  " Gym: 2 heavy strength sessions + 1 short core/mobility session.")


def _read() -> dict:
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM athlete_settings WHERE key = 'training_focus';")
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception:
        row = None
    return (row or {}).get("value") or {}


def focus_on(value: dict, day: date) -> tuple[str, str | None, dict | None]:
    """(mode, since, next still ahead) on `day` from the stored setting."""
    mode = value.get("mode") if value.get("mode") in MODES else DEFAULT
    since, nxt = value.get("since"), value.get("next")
    if nxt and nxt.get("mode") in MODES and nxt.get("from"):
        if day >= date.fromisoformat(nxt["from"]):
            return nxt["mode"], nxt["from"], None
        return mode, since, nxt
    return mode, since, None


def get_focus(day: date | None = None) -> dict:
    """{'mode': 'cycling'|'dual', 'since': iso date or None, 'next': {mode, from, label} or None,
    **MODES[mode]} - the focus on `day` (default today)."""
    mode, since, nxt = focus_on(_read(), day or date.today())
    out = {"mode": mode, "since": since, **MODES[mode], "next": None}
    if nxt:
        label = MODES[nxt["mode"]]["label"]
        out["next"] = {"mode": nxt["mode"], "from": nxt["from"], "label": label}
        out["short"] = (f"{out['short']} - from {date.fromisoformat(nxt['from']):%a %d %b %Y}: "
                        f"{MODES[nxt['mode']]['short']} (decided by the athlete)")
    return out


def _write(value: dict):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO athlete_settings (key, value, updated_at) VALUES ('training_focus', %s, now())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
            """, (json.dumps(value),))
        conn.commit()
    finally:
        conn.close()


def set_focus(mode: str) -> dict:
    """The focus from today (the dashboard switch). A scheduled change still ahead is kept."""
    if mode not in MODES:
        raise ValueError(f"Unknown training focus {mode!r}")
    value = {"mode": mode, "since": date.today().isoformat()}
    nxt = _read().get("next")
    if nxt and nxt.get("from") and date.fromisoformat(nxt["from"]) > date.today() and nxt.get("mode") != mode:
        value["next"] = nxt
    _write(value)
    return get_focus()


def schedule_focus(mode: str | None, start: date | None = None) -> dict:
    """Schedules the focus `mode` from `start` (a Monday); mode=None cancels the schedule."""
    value = _read()
    if mode is None:
        value.pop("next", None)
    else:
        if mode not in MODES:
            raise ValueError(f"Unknown training focus {mode!r}")
        if not start or start <= date.today():
            raise ValueError("a scheduled change needs a date after today")
        value = {**value, "next": {"mode": mode, "from": start.isoformat()}}
    _write(value)
    return get_focus()


# Race and taper weeks (core/periodization.py) keep their own session mix in dual mode too.
FIXED_PHASES = ("Race", "Taper")


def adjust_sessions(sessions: dict | None, is_deload: bool, mode: str, phase: str | None = None) -> dict | None:
    """Dual mode: 2-3 runs, 3-4 rides, 2-3 gym. Keeps the cycling plan's bike quality (at most 2),
    fills the rest of the rides with endurance; deloads sit at the bottom of each range.
    Cycling mode: the plan's own mix, gym capped at CYCLING_GYM_MAX."""
    if sessions and mode == "cycling" and int(sessions.get("weights", 0)) > CYCLING_GYM_MAX:
        return {**sessions, "weights": CYCLING_GYM_MAX}
    if not sessions or mode != "dual" or phase in FIXED_PHASES:
        return sessions
    if is_deload:
        return {"endurance": DUAL_RIDES_DELOAD, "sst": 0, "vo2": 0, "run": DUAL_RUNS_DELOAD, "weights": DUAL_GYM_DELOAD}
    vo2 = min(int(sessions.get("vo2", 0)), MAX_BIKE_QUALITY)
    sst = min(int(sessions.get("sst", 0)), MAX_BIKE_QUALITY - vo2)
    if phase == "Race prep" and int(sessions.get("run", 0)) < 2:
        # Before a BIKE A race the bike comes first: running drops to 2 (the long run + an easy
        # run keep the run base), the third run becomes a ride. Run race prep keeps its own runs.
        return {"endurance": DUAL_RIDES + 1 - sst - vo2, "sst": sst, "vo2": vo2, "run": DUAL_RUNS - 1,
                "weights": DUAL_GYM}
    return {"endurance": DUAL_RIDES - sst - vo2, "sst": sst, "vo2": vo2, "run": DUAL_RUNS,
            "weights": DUAL_GYM_BASE if phase == "Base" else DUAL_GYM}


def adjust_focus_text(text: str | None, is_deload: bool, mode: str, phase: str | None = None) -> str | None:
    if not text or mode != "dual" or phase in FIXED_PHASES:
        return text
    if text.startswith("Base - aerobic foundation"):
        return text + RUN_FOCUS_BASE
    return text + RUN_FOCUS[bool(is_deload)]
