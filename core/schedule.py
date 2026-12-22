"""
The rolling 7-day plan: what to do on each of the next 7 days, laid out in code (no LLM) from
the week's planned session mix (training_blocks + the training focus), what was already done
this week, the availability file (days off, limited days, pinned sessions), readiness and the
hard/easy rules.

It is stateless: every read re-derives the week from what was actually done, so it adapts by
itself after every sync. A skipped hard ride is still "to do" and moves to the next day that
isn't next to another hard day; a hard ride cut short still counts when it reached the
quality threshold (core/plan.classify) and otherwise stays to do; when the days run out, the
filler goes first (an easy ride, then an easy run, then the third gym session) and the key
sessions stay (bike quality, run quality, long ride, long run). Nothing is ever doubled up to
"make up" a missed session. Once a session of today is done, today keeps the rest of its morning
plan (state/plan_today.json): the second session of a double day is not re-planned. A session pushed to Intervals.icu (core/workouts.py) and done with
>= 80% compliance counts as that session, whatever the zone times say.

Rules for the layout (the dual-sport week in core/focus.py):
- at most one endurance session a day; gym can share a day,
- hard sessions (bike quality, run quality, heavy legs gym) never on consecutive days - also
  not the day after yesterday's hard session,
- heavy legs gym goes on a hard day, after the quality session,
- the long ride and long run prefer the weekend and need a day with enough time,
- day 1 follows readiness: red -> nothing hard; amber -> the hard session loses one rep of its
  main set (amber_text, pinned sessions included) with the warm-up test, easy sessions are ~20%
  shorter (core/workouts.py), gym ~20% lighter; running limits (core/readiness.running_limit)
  turn quality runs easy. The trim is written into the session's text, so the plan, the briefing,
  the workout on Intervals.icu and the coach all show the same dose.

Sessions get concrete targets from the training FTP, the heart-rate zones of the last run and
the measured thresholds (core/thresholds.py: Zone 2 up to just under LT1, easy runs under the run
LT1, sub-threshold runs by LTHR and critical speed). Tests (FTP, CS) come from the test calendar
(core/testing.py), which places them by the long-term plan: the FTP test at the end of a
recovery week, the CS test as the first quality run after it.
The head coach's next session is day 1 of this plan (agents/ai_coach.py rule 19).
"""
import itertools
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from core import availability, progression, testing
from core.focus import get_focus
from core.gym import LEG_WORDS, WEIGHTS_TYPES
from core.overview import cached, query
from core.metrics import FTP_TEST_NAME
from core.plan import LONG_RIDE_MIN, RIDE_TYPES, RUN_TYPES, classify, run_kind, week_block

logger = logging.getLogger("AI_COACH_V1.schedule")

TZ = ZoneInfo("Europe/Bratislava")
DAYS = 7
WEEKDAY = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

HARD = {"bike_q", "run_q", "gym_legs", "ftp_test", "run_test"}
ENDURANCE = {"bike_q", "long_ride", "ride", "run_q", "long_run", "run", "ftp_test", "run_test"}
SPORT = {"bike_q": "ride", "long_ride": "ride", "ride": "ride", "run_q": "run", "long_run": "run", "run": "run",
         "gym_legs": "gym", "gym_upper": "gym", "gym_core": "gym", "ftp_test": "ride", "run_test": "run"}
# Minutes a day needs for the session (limited days).
NEEDS = {"bike_q": 45, "run_q": 35, "long_ride": 90, "long_run": 50, "ride": 30, "run": 25, "ftp_test": 70,
         "run_test": 65}
# A gym session's shortest useful version, for a limited day's minutes (the day's total, endurance included).
GYM_NEEDS = {"gym_legs": 40, "gym_upper": 30, "gym_core": 25}
# Key sessions, most important first, and how much keeping each one is worth to the layout.
KEY_WEIGHT = {"ftp_test": 105, "bike_q": 100, "run_test": 95, "run_q": 90, "long_ride": 80, "long_run": 70}
# Tests: which week comes from the test calendar (core/testing.py, by the long-term plan); here
# only the day-level rules: never within 2 weeks of an illness (a test at the dip would set every
# target too low), never on a first day that isn't green, the CS test not while running is limited.
TESTS = {"ftp_test", "run_test"}
RAMP_RE = re.compile(r"\bramp\b", re.IGNORECASE)   # a pinned FTP test as a ramp test (core/workouts.py)
TEST_AFTER_ILLNESS_DAYS = 14
RUN_TEST_NAME = re.compile(r"\brun(ning)? test\b|\b5 ?k(m)?\b.*\b(tt|time trial)\b|\blthr test\b"
                           r"|\b30 ?min(ute)?s? (run )?test\b|\bcs test\b|\bcritical speed\b", re.IGNORECASE)
# Long-run progression: ~10% over the longest run of the last 30 days (single-run spikes are the
# injury risk, core/injury_checks.check_run_spikes), between these bounds.
LONG_RUN_GROWTH = 1.10
LONG_RUN_BOUNDS = (45, 120)
DURABILITY_TEST_NAME = re.compile(r"\bdurability test\b", re.IGNORECASE)
LONG_RIDE_BOUNDS = (120, 240)   # minutes: never under 2 h (the old fixed long ride), at most 4 h
LONG_RIDE_STEP = 15             # minutes over the longest ride of the last 30 days
SECOND_BIKE_Q_WEIGHT = 60   # a second bike quality session ranks below one quality session per sport
QUALITY_PHASES = {"Build", "Race prep"}
TITLES = {"bike_q": "Bike quality", "long_ride": "Long ride", "ride": "Easy ride", "run_q": "Quality run",
          "long_run": "Long run", "run": "Easy run", "gym_legs": "Gym - heavy legs", "gym_upper": "Gym - upper body + core",
          "gym_core": "Gym - core + mobility", "ftp_test": "FTP test", "run_test": "CS test (run)"}


def detail_text(s: dict) -> str:
    """The session's detail without its own title in front: a pinned part the coach wrote as
    "Gym - heavy legs: Squat ..." would otherwise read "Gym - heavy legs: Gym - heavy legs: Squat"."""
    detail, title = s["detail"], s["title"].strip()
    if title and detail[:len(title) + 1].lower() == title.lower() + ":":
        return detail[len(title) + 1:].lstrip() or detail
    return detail


def session_text(s: dict, tag: str = "") -> str:
    """"Title: detail" - the title once (detail_text)."""
    return f"{s['title']}{tag}: {detail_text(s)}"


# --- what the week asks for and what's done ---

def _week_kind(monday: date) -> tuple[str | None, dict | None]:
    """(periodization kind like 'build_2', the training_blocks row with the focus applied)."""
    from core.periodization import FOCUS
    rows = query("SELECT primary_focus FROM training_blocks WHERE start_date <= %s AND end_date >= %s "
                 "ORDER BY start_date LIMIT 1;", (monday + timedelta(days=3), monday + timedelta(days=3)))
    kind = next((k for k, text in FOCUS.items() if rows and rows[0]["primary_focus"] == text), None)
    return kind, week_block(monday)


def _done(start: date, end: date) -> list[dict]:
    """Training between start and end (local days): kind, day and whether it was hard."""
    rows = query("""
        SELECT id, (start_time AT TIME ZONE %s)::date AS day, type, name, moving_time_sec,
               raw_payload->'icu_zone_times' AS pz, raw_payload->'icu_hr_zone_times' AS hz,
               raw_payload->>'paired_event_id' AS paired, raw_payload->>'compliance' AS compliance
        FROM activities WHERE superseded_by IS NULL
          AND (start_time AT TIME ZONE %s)::date BETWEEN %s AND %s ORDER BY start_time;
    """, (str(TZ), str(TZ), start, end))
    from core import workouts   # lazy: core.workouts imports this module
    events = workouts.pushed_events()
    out = []
    for r in rows:
        mins = (r["moving_time_sec"] or 0) / 60
        planned = workouts.match(r["paired"], r["compliance"], events) if r["paired"] else None
        # What the last-7-days view (core/last_week.py) needs to set it against the plan.
        extra = {"id": r.get("id"), "sport": _sport(r["type"]), "type": r["type"],
                 "event": int(r["paired"]) if str(r["paired"] or "").isdigit() else None,
                 "pct": workouts.pct(r["compliance"])}
        if planned and planned["completed"] and SPORT[planned["kind"]] == _sport(r["type"]):
            # Done as planned (>= 80% compliance): it counts as the planned session even when
            # the zone times alone wouldn't classify it that way (HR lag on short reps, a long
            # ride a few minutes short).
            item = {"day": r["day"], "kind": planned["kind"], "name": r["name"], "minutes": round(mins),
                    "compliance": planned["compliance"], **extra}
            if planned["kind"] == "bike_q" and "VO2" in (planned.get("name") or ""):
                item["flavor"] = "vo2"
            out.append(item)
            continue
        if r["type"] in RUN_TYPES and RUN_TEST_NAME.search(r["name"] or ""):
            k = "run_test"
        elif r["type"] in RIDE_TYPES and FTP_TEST_NAME.search(r["name"] or ""):
            k = "ftp_test"
        elif r["type"] in RUN_TYPES:
            k = {"quality": "run_q", "long": "long_run", "easy": "run"}[run_kind(r["hz"], r["moving_time_sec"])]
        elif r["type"] in RIDE_TYPES:
            c = classify(r["type"], r["pz"], r["hz"])
            k = "bike_q" if c in ("sst", "vo2") else "long_ride" if mins >= LONG_RIDE_MIN else "ride"
            if c == "vo2":
                out.append({"day": r["day"], "kind": k, "flavor": "vo2", "name": r["name"], "minutes": round(mins), **extra})
                continue
        elif r["type"] in WEIGHTS_TYPES:
            k = "gym_legs" if LEG_WORDS.search(r["name"] or "") else "gym_upper"
        else:
            continue
        out.append({"day": r["day"], "kind": k, "name": r["name"], "minutes": round(mins), **extra})
    return out


def _sport(activity_type: str) -> str | None:
    if activity_type in RUN_TYPES:
        return "run"
    if activity_type in RIDE_TYPES:
        return "ride"
    return "gym" if activity_type in WEIGHTS_TYPES else None


def _todo(monday: date, done: list[dict]) -> tuple[dict, list[str]]:
    """(week info, sessions still to do this week, most important first)."""
    kind, block = _week_kind(monday)
    if not block or not block.get("sessions"):
        return {"kind": kind, "phase": None, "deload": False}, []
    s = {k: int(v or 0) for k, v in block["sessions"].items()}
    phase, deload = block["phase"], bool(block["is_deload"])
    info = {"kind": kind, "phase": phase, "deload": deload, "focus": block["primary_focus"],
            "mix": {k: v for k, v in s.items() if v},
            "vo2_left": max(0, s.get("vo2", 0) - sum(1 for d in done if d.get("flavor") == "vo2"))}
    as_quality = {"ftp_test": "bike_q", "run_test": "run_q"}   # a test is that week's quality session
    n = {k: sum(1 for d in done if as_quality.get(d["kind"], d["kind"]) == k) for k in TITLES}
    rides_left = max(0, s.get("endurance", 0) + s.get("sst", 0) + s.get("vo2", 0)
                     - n["bike_q"] - n["long_ride"] - n["ride"])
    runs_left = max(0, s.get("run", 0) - n["run_q"] - n["long_run"] - n["run"])
    gym_left = max(0, s.get("weights", 0) - n["gym_legs"] - n["gym_upper"])

    rides, runs, gym = [], [], []
    for _ in range(min(rides_left, max(0, s.get("sst", 0) + s.get("vo2", 0) - n["bike_q"]))):
        rides.append("bike_q")
    if len(rides) < rides_left and not n["long_ride"] and s.get("endurance", 0):
        rides.append("long_ride")
    rides += ["ride"] * (rides_left - len(rides))
    # One run a week (cycling focus, 2026-12-08): maintenance - an easy run, not a quality or long run.
    maintenance = s.get("run", 0) <= 1
    if runs_left and not n["run_q"] and phase in QUALITY_PHASES and not deload and not maintenance:
        runs.append("run_q")
    if len(runs) < runs_left and not n["long_run"] and not maintenance:
        runs.append("long_run")
    runs += ["run"] * (runs_left - len(runs))
    if gym_left and not n["gym_legs"]:
        gym.append("gym_legs")
    gym += ["gym_upper" if not n["gym_upper"] and "gym_upper" not in gym else "gym_core"
            for _ in range(gym_left - len(gym))]
    # Filler order (dropped first when days run out) is the reverse of this list.
    keys = [k for k in ("bike_q", "run_q", "long_ride", "long_run") for _ in range(rides.count(k) + runs.count(k))]
    easy = [k for pair in itertools.zip_longest([r for r in runs if r == "run"], [r for r in rides if r == "ride"])
            for k in pair if k]
    return info, keys + easy + gym


# --- the days ---

PIN_RULES = [  # (pattern, kind) for sessions the athlete pinned in chat
    (r"gym|weights?|strength|squat|deadlift", None),
    (r"\brun|jog", "run"),
    (r"ride|bike|cycling|spin|zwift|trainingpeaks|gravel|mtb", "ride"),
]
PIN_HARD = re.compile(r"threshold|tempo|vo2|sweet ?spot|interval|hills?\b|repeats|\d+\s*x\s*\d+", re.IGNORECASE)
PIN_LONG = re.compile(r"\blong\b", re.IGNORECASE)


PIN_NOT = re.compile(r"\b(?:no|not|without|skip|instead of)\s+(?:the\s+|a\s+)?\w+")
# A test named in a pin is the test, not just a ride or a run ("FTP test (20 min) ...", "Ride - FTP
# ramp test ..."); "no FTP test today, the test is on Thursday" names none (the negation is blanked).
PIN_TESTS = [
    (r"\bftp\b[^.;:+]{0,20}\btest\b|\bramp test\b|\b20[ -]?min(?:ute)?s? (?:ftp )?test\b", "ftp_test", "ride"),
    (r"\bcs test\b|\bcritical speed test\b|\brun(?:ning)? test\b", "run_test", "run"),
]
# Where an add-on starts ("... + Gym - light full body", "... Later in the day, optional add-on: light
# strength"): the last of these before the add-on's gym word.
PIN_SPLIT = re.compile(r"\s\+\s|;|\.\s|\bthen\b|\blater\b|\bplus\b|\balso\b|\band\b")
PIN_LIGHT = re.compile(r"\blight\b|nothing heavy|\beasy\b", re.IGNORECASE)
PIN_UPPER = re.compile(r"\bupper\b|\bpush\b|\bpull\b|\barms?\b|\bchest\b|\bback\b", re.IGNORECASE)
PIN_CORE = re.compile(r"\bcore\b|mobility|stretch", re.IGNORECASE)


def _gym_kind(text: str) -> str:
    """Heavy legs only when the text names legs and doesn't call it light ("Light full body 30 min,
    nothing heavy" is no leg day: not a hard session for the spacing)."""
    if LEG_WORDS.search(text) and not PIN_LIGHT.search(text):
        return "gym_legs"
    if PIN_CORE.search(text) and not PIN_UPPER.search(text) and not LEG_WORDS.search(text):
        return "gym_core"
    return "gym_upper"


def pin_sessions(text: str) -> list[tuple[str, str]]:
    """[(kind, text)] of a pinned session: the main session, and the gym add-on when the text
    has one ("FTP test ... + Gym - light full body" is the test and a light gym session, each with
    its own part of the text). The first sport named decides ("Bike quality, then gym" is a ride);
    a negated one doesn't count ("... No gym."); a named test is the test (2026-12-08: "FTP test
    ... + Gym" was planned as a heavy-legs gym day and the FTP test was dropped)."""
    # Negations blanked with spaces, so positions in `t` are positions in `text`.
    t = PIN_NOT.sub(lambda m: " " * len(m.group()), text.lower())
    hits = [(m.start(), sport) for pattern, sport in PIN_RULES if (m := re.search(pattern, t))]
    hits += [(m.start(), sport) for pattern, _, sport in PIN_TESTS if (m := re.search(pattern, t))]
    sport = min(hits, key=lambda h: h[0])[1] if hits else "ride"
    if sport is None:
        return [(_gym_kind(t), text)]
    main, main_t, extra = text, t, []
    gym = re.search(PIN_RULES[0][0], t)
    if gym:
        start = min(h[0] for h in hits if h[1] is not None)
        cuts = [m for m in PIN_SPLIT.finditer(t, start, gym.start())]
        cut = cuts[-1].start() if cuts else gym.start()
        main, main_t = text[:cut].strip(" .;,+-"), t[:cut]
        addon = text[cut:].strip(" .;,+-")
        extra = [(_gym_kind(addon), addon[:1].upper() + addon[1:])]
    test = next((k for pattern, k, s in PIN_TESTS if s == sport and re.search(pattern, main_t)), None)
    if test:
        kind = test
    elif PIN_HARD.search(main_t):
        kind = "run_q" if sport == "run" else "bike_q"
    elif PIN_LONG.search(main_t):
        kind = "long_run" if sport == "run" else "long_ride"
    else:
        kind = sport
    return [(kind, main)] + extra


def pin_kind(text: str) -> str:
    """The kind of a pinned text's main session (pin_sessions)."""
    return pin_sessions(text)[0][0]


# --- structured pins (2026-12-08) ---
# A pin carries `parts`: [{kind, text}] - the main session and an optional add-on, each with its
# kind - so the plan doesn't guess the kinds from the athlete's words. The coach's tools name the
# kinds (agents/tools.py); a pin saved without them (the weekly review, an older proposal) gets
# the text's reading frozen when it is saved, so what the athlete saw at Apply is what is planned.
PIN_KINDS = tuple(SPORT)
GYM_KINDS = ("gym_legs", "gym_upper", "gym_core")


def make_parts(session: str, kind: str | None = None, addon: str | None = None,
               addon_kind: str | None = None) -> list[dict]:
    """The parts of a pinned day. With `kind` the coach said what the session is (and `addon`
    is a second session that day, `addon_kind` its kind, default from its text); without, the
    text is read (pin_sessions). Raises ValueError for an unknown kind or a clash."""
    if not kind:
        return [{"kind": k, "text": t} for k, t in pin_sessions(session)]
    if kind not in SPORT:
        raise ValueError(f"unknown session kind {kind!r} - one of {', '.join(PIN_KINDS)}")
    parts = [{"kind": kind, "text": session.strip()}]
    if (addon or "").strip():
        ak = addon_kind or _gym_kind(addon.lower())
        if ak not in SPORT:
            raise ValueError(f"unknown add-on kind {ak!r} - one of {', '.join(PIN_KINDS)}")
        if SPORT[ak] != "gym" and SPORT[kind] != "gym":
            raise ValueError("two endurance sessions on one day - the add-on can only be gym")
        if ak == kind:
            raise ValueError("the add-on is the same kind as the main session")
        parts.append({"kind": ak, "text": addon.strip()})
    return parts


def parts_text(parts: list[dict]) -> str:
    """The pinned day as one line (what the athlete reads in availability, the coach's context)."""
    return " + ".join(p["text"] for p in parts)


def parts_label(parts: list[dict]) -> str:
    """How the plan reads a pin: 'FTP test + Gym - light'."""
    out = []
    for p in parts:
        title = TITLES[p["kind"]]
        if SPORT[p["kind"]] == "gym" and PIN_LIGHT.search(p["text"]):
            title = "Gym - light"
        elif p["kind"] == "ftp_test" and RAMP_RE.search(p["text"]):
            title = "FTP ramp test"
        out.append(title)
    return " + ".join(out)


def pin_parts(pin: dict | None) -> dict:
    """{kind: its text} of a pinned availability entry: its stored parts, else the text read."""
    if not pin:
        return {}
    parts = pin.get("parts")
    if parts and all(isinstance(p, dict) and p.get("kind") in SPORT for p in parts):
        return {p["kind"]: p["text"] for p in parts}
    return dict(pin_sessions(pin["session"]))


def _days(start: date, avail: dict, n: int = DAYS) -> list[dict]:
    out = []
    for i in range(n):
        d = start + timedelta(days=i)
        st = availability.day_status(d, avail)
        pin = availability.planned_session(d, avail)
        kind = st["kind"] if st else "available"
        out.append({"date": d, "status": kind, "max_minutes": st.get("max_minutes") if st else None,
                    "without": availability.without(d, avail),
                    "off": kind in availability.NO_TRAINING, "pin": pin and pin["session"],
                    "pin_parts": pin_parts(pin), "pin_as_is": bool(pin and pin.get("as_is")), "sessions": []})
    return out


# --- amber readiness, written into the session's text ---
# One rep fewer in the main set (as core/workouts._interval_session did on its own before), for
# the plan's quality sessions and for pinned ones alike: "Threshold 3x10 min ..., 5 min easy
# between (~65 min)" -> "Threshold 2x10 min ..., 5 min easy between (~50 min)". The main set is
# the biggest "N x M" block of the text (not the strides), and a type never drops below its floor.
REPS_RE = re.compile(r"(\d+)\s*[x×]\s*(\d+)\s*(min|s)\b")
SESSION_TOTAL_RE = re.compile(r"~(\d+) min\b")
BETWEEN_RE = re.compile(r"(\d+) min (?:easy|jog)(?: recover(?:y|ies))? between")
AMBER_HARD_NOTE = "amber readiness: one rep fewer ({change}), start with the warm-up test"
AMBER_HARD_NOTE_KEPT = "amber readiness: start with the warm-up test (already the shortest main set)"
AMBER_EASY_NOTE = "amber readiness: ~20% shorter, start with the warm-up test"
AMBER_GYM_NOTE = "amber readiness: same lifts, ~20% lighter weights"
# A session the athlete applied for today itself (availability `as_is`): done as written, no trim.
AMBER_AS_IS_NOTE = ("amber readiness: kept as you asked - start with the warm-up test; "
                    "if HR runs high or the legs feel heavy, stop a rep early")
AMBER_TEST_NOTE = ("amber readiness: a test needs fresh legs - go only if the warm-up steps feel normal; "
                   "if not, ride easy and ask the coach to move the test")
RED_TEST_NOTE = "red readiness: no test today - ride easy or rest, and ask the coach to move the test"


def _min_reps(text: str) -> int:
    low = text.lower()
    if "vo2" in low:
        return 3
    return 1 if re.search(r"tempo|hill", low) else 2


def amber_text(detail: str) -> tuple[str, str | None]:
    """(text, change like "3x10 -> 2x10") - the main set one rep shorter for amber readiness; the
    text unchanged (and None) when there is no "N x M" main set or it is already at its floor."""
    hits = list(REPS_RE.finditer(detail or ""))
    if not hits:
        return detail, None
    m = max(hits, key=lambda h: int(h.group(1)) * int(h.group(2)) * (60 if h.group(3) == "min" else 1))
    reps, on, unit = int(m.group(1)), int(m.group(2)), m.group(3)
    if reps - 1 < _min_reps(detail):
        return detail, None
    text = f"{detail[:m.start()]}{reps - 1}x{on} {unit}{detail[m.end():]}"
    on_min = on if unit == "min" else on / 60
    rec = BETWEEN_RE.search(detail)
    off_min = int(rec.group(1)) if rec else on_min if "equal easy recoveries" in detail else 0
    total = SESSION_TOTAL_RE.search(text)
    if total:
        new_total = 5 * round((int(total.group(1)) - on_min - off_min) / 5)
        text = text[:total.start()] + f"~{int(new_total)} min" + text[total.end():]
    unit_short = "" if unit == "min" else unit
    return text, f"{reps}x{on}{unit_short} -> {reps - 1}x{on}{unit_short}"


MINUTES_RE = re.compile(r"(\d+)(?:-(\d+))? min\b")
AMBER_EASY_TRIM = 0.8


def amber_easy_text(detail: str) -> tuple[str, str | None]:
    """(text, change like "60-75 min -> 55 min") - an easy session ~20% shorter for amber
    readiness: its first duration becomes one number, which core/workouts.py builds as written."""
    m = MINUTES_RE.search(detail or "")
    if not m:
        return detail, None
    lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
    mins = max(20, 5 * round((lo + hi) / 2 * AMBER_EASY_TRIM / 5))
    return f"{detail[:m.start()]}{mins} min{detail[m.end():]}", f"{m.group(0)} -> {mins} min"


def _fits(kind: str, day: dict) -> bool:
    return (not day["off"] and SPORT[kind] not in day.get("without", ())
            and (day["max_minutes"] is None or day["max_minutes"] >= NEEDS.get(kind, 0)))


def _place_keys(keys: list[str], days: list[dict], hard_before: set[date], no_hard: set[date],
                no_test: frozenset = frozenset(), late: frozenset = frozenset()) -> dict:
    """Best assignment {index in keys: day index} for the key sessions (unplaced ones are dropped).
    Tests never go on `no_test` days; kinds in `late` prefer Fri-Sun (the FTP test at the end of a
    recovery week). Tiny search space (<= 5 sessions, <= 7 days), so it simply tries everything."""
    free = [i for i, d in enumerate(days) if not d["off"] and not d["sessions"]]
    best, best_score = {}, float("-inf")
    weight = [SECOND_BIKE_Q_WEIGHT if kind == "bike_q" and keys[:k].count("bike_q") else KEY_WEIGHT[kind]
              for k, kind in enumerate(keys)]

    def score(assign: dict) -> float:
        hard_days = {days[i]["date"] for k, i in assign.items() if keys[k] in HARD} | hard_before
        total = 0.0
        for k, i in assign.items():
            kind, d = keys[k], days[i]["date"]
            total += weight[k]
            if kind in HARD:
                if d - timedelta(days=1) in hard_days or d + timedelta(days=1) in hard_days or d in no_hard:
                    return float("-inf")
                if kind in TESTS and d in no_test:
                    return float("-inf")
                if kind in late:
                    total += 8 if d.weekday() >= 4 else 0
                total -= i * 0.5                       # earlier leaves room to move a missed one
                if any(abs((d - h).days) == 2 for h in hard_days if h != d):
                    total += 0                          # one easy day between is fine
            if kind in ("long_ride", "long_run"):
                total += 6 if d.weekday() >= 5 else 0   # weekend
                if days[i]["max_minutes"] is None:
                    total += 2
        long_days = [days[i]["date"] for k, i in assign.items() if keys[k] in ("long_ride", "long_run")]
        for d in long_days:  # don't put a hard session right after a long one
            if d + timedelta(days=1) in hard_days:
                total -= 4
        return total

    def search(k: int, assign: dict, used: set):
        nonlocal best, best_score
        if k == len(keys):
            sc = score(assign)
            if sc > best_score:
                best, best_score = dict(assign), sc
            return
        for i in free:
            if i not in used and _fits(keys[k], days[i]):
                assign[k] = i
                search(k + 1, assign, used | {i})
                del assign[k]
        search(k + 1, assign, used)   # drop it

    search(0, {}, set())
    return best


def _layout(days: list[dict], todo: list[str], hard_before: set[date], no_hard: set[date],
            no_test: frozenset = frozenset(), late: frozenset = frozenset()) -> list[str]:
    """Places todo into days (mutates them); returns the dropped sessions."""
    keys = [k for k in todo if k in KEY_WEIGHT]
    easy = [k for k in todo if k in ("ride", "run")]
    gym = [k for k in todo if SPORT[k] == "gym"]
    placed = _place_keys(keys, days, hard_before, no_hard, no_test, late)
    dropped = [keys[k] for k in range(len(keys)) if k not in placed]
    for k, i in placed.items():
        days[i]["sessions"].append(keys[k])

    # Easy sessions: one per free day, alternating sports where possible.
    prev_sport = None
    for day in days:
        if day["off"] or any(SPORT[s] != "gym" for s in day["sessions"]) or not easy:
            prev_sport = next((SPORT[s] for s in day["sessions"] if SPORT[s] != "gym"), None)
            continue
        options = [k for k in easy if _fits(k, day)]
        if not options:
            prev_sport = None
            continue
        pick = next((k for k in options if SPORT[k] != prev_sport), options[0])
        easy.remove(pick)
        day["sessions"].append(pick)
        prev_sport = SPORT[pick]
    dropped += easy

    # Gym: heavy legs on a hard day (bike quality first), never the day before a hard session;
    # the rest on easy or rest days, one gym session a day.
    hard_days = {d["date"] for d in days if any(s in HARD for s in d["sessions"])} | hard_before
    for g in gym:
        def ok(day, g=g):
            # A limited day's minutes are the whole day's (2026-12-21: heavy legs 40-45 min went on the
            # 45-min Christmas Day on top of the sweet spot ride).
            room = day["max_minutes"] is None or \
                sum(NEEDS.get(s, 0) for s in day["sessions"]) + GYM_NEEDS.get(g, 30) <= day["max_minutes"]
            return (not day["off"] and "gym" not in day.get("without", ()) and room
                    and not any(SPORT[s] == "gym" for s in day["sessions"]))
        if g == "gym_legs":
            cands = [d for d in days if ok(d) and "bike_q" in d["sessions"]] or \
                    [d for d in days if ok(d) and "run_q" in d["sessions"]] or \
                    [d for d in days if ok(d) and d["date"] not in no_hard
                     and d["date"] + timedelta(days=1) not in hard_days
                     and d["date"] - timedelta(days=1) not in hard_days
                     and not any(s in ("long_ride", "long_run") for s in d["sessions"])]
        else:
            cands = [d for d in days if ok(d) and not any(s in HARD for s in d["sessions"])
                     and not any(s in ("long_ride", "long_run") for s in d["sessions"])] or \
                    [d for d in days if ok(d) and not any(s in HARD for s in d["sessions"])]
        if cands:
            cands[0]["sessions"].append(g)
            if g == "gym_legs":
                hard_days.add(cands[0]["date"])
        else:
            dropped.append(g)
    return dropped


def _week_meta(monday: date) -> tuple[str | None, bool]:
    """(phase, deload) of a week from the long-term plan, for the test calendar."""
    block = _week_kind(monday)[1]
    return (block["phase"], bool(block["is_deload"])) if block else (None, False)


def _add_test(test: str, todo: list[str]) -> bool:
    """Puts the test in place of the week's quality session of its sport (or an easy one of it)."""
    for k in (("bike_q", "ride", "long_ride") if test == "ftp_test" else ("run_q", "run")):
        if k in todo:
            todo[todo.index(k)] = test
            return True
    return False


def _test_ok(test: str, on: date, run_limit: str, avail: dict, days: list[dict]) -> bool:
    """Day-level rules for a test the calendar put in this week (and not already planned earlier)."""
    if any(test in d["sessions"] for d in days):
        return False
    if test == "run_test" and run_limit != "none":
        return False
    ill = availability.last_illness_end(on, avail)
    return not (ill and (on - ill).days < TEST_AFTER_ILLNESS_DAYS)


def _test_hold(test: str, on: date, run_limit: str, avail: dict, readiness: dict) -> str:
    """Why a test the calendar put in this week isn't in the plan (the week card says so)."""
    if test == "run_test" and run_limit != "none":
        why = "; ".join((readiness.get("running") or {}).get("reasons") or [])
        return "running is limited this week" + (f" ({why})" if why else "")
    ill = availability.last_illness_end(on, avail)
    if ill and (on - ill).days < TEST_AFTER_ILLNESS_DAYS:
        return "too soon after the illness"
    return "no session of its sport left to replace this week"


def _durability_test_due(on: date, t: dict, info: dict, level: str, avail: dict) -> bool:
    """A durability test (the long ride as Zone 2 + 20 min all-out) every DURABILITY_TEST_EVERY_DAYS
    in Build / race prep: not in a deload week, not on an amber/red week, not soon after an illness."""
    from core.durability import DURABILITY_TEST_EVERY_DAYS
    if info.get("deload") or info.get("phase") not in QUALITY_PHASES or level != "green":
        return False
    ill = availability.last_illness_end(on, avail)
    if ill and (on - ill).days < TEST_AFTER_ILLNESS_DAYS:
        return False
    last = t.get("last_durability_test")
    return last is None or (on + timedelta(days=6 - on.weekday()) - last).days >= DURABILITY_TEST_EVERY_DAYS


# --- concrete targets ---

def _recorded_tests() -> list[dict]:
    """The tests core/fitness_tests.py recognised (by the planned workout's name too, so a test left
    as 'Morning Run' counts - 2026-12-21) with their verdict: [{kind, day, valid}]."""
    try:
        return query("SELECT kind, day, valid FROM fitness_tests WHERE day > now() - interval '400 days';")
    except Exception as e:
        logger.warning(f"Recorded fitness tests unavailable: {e}")
        return []


def _last_test(named: list[date], kinds: set[str], recorded: list[dict]) -> date | None:
    """The last test day: a valid recorded test, or an activity named as a test - unless that day's
    test was recorded as not usable (then it's still due: a retest, never counted as tested)."""
    bad = {r["day"] for r in recorded if r["kind"] in kinds and not r["valid"]}
    days = [r["day"] for r in recorded if r["kind"] in kinds and r["valid"]] + [d for d in named if d not in bad][:1]
    return max(days) if days else None


def _targets() -> dict:
    """Training FTP and the run heart-rate zones (tops of Z1..Z4) from the latest run."""
    from core.db import get_connection
    from core.metrics import load_athlete_profile
    conn = get_connection()
    try:
        profile = load_athlete_profile(conn)
    finally:
        conn.close()
    ftp = profile.get("ftp")
    rows = query("""SELECT raw_payload->'icu_hr_zones' AS z, raw_payload->>'lthr' AS lthr FROM activities
                    WHERE superseded_by IS NULL AND type IN ('Run', 'TrailRun') AND raw_payload ? 'icu_hr_zones'
                    ORDER BY start_time DESC LIMIT 1;""")
    hr = rows[0]["z"] if rows and rows[0]["z"] else [141, 149, 157, 166]
    names = query("""SELECT type, name, (start_time AT TIME ZONE %s)::date AS day, moving_time_sec FROM activities
                     WHERE superseded_by IS NULL AND type IN ('Ride', 'VirtualRide', 'GravelRide', 'MountainBikeRide', 'Run', 'TrailRun')
                       AND start_time > now() - interval '400 days' ORDER BY start_time DESC;""", (str(TZ),))
    tests = _recorded_tests()
    last_ftp = _last_test([r["day"] for r in names if r["type"] in RIDE_TYPES and FTP_TEST_NAME.search(r["name"] or "")],
                          {"ramp", "ftp20"}, tests)
    if profile.get("ftp_updated"):   # a newly set FTP counts as tested (core/metrics.training_ftp)
        last_ftp = max(d for d in (last_ftp, date.fromisoformat(profile["ftp_updated"])) if d)
    last_run = _last_test([r["day"] for r in names if r["type"] in RUN_TYPES and RUN_TEST_NAME.search(r["name"] or "")],
                          {"cs"}, tests)
    last_dur = _last_test([r["day"] for r in names if r["type"] in RIDE_TYPES
                           and DURABILITY_TEST_NAME.search(r["name"] or "")], {"durability"}, tests)
    recent = [r["moving_time_sec"] / 60 for r in names if r["type"] in RUN_TYPES and r["moving_time_sec"]
              and r["day"] >= _today() - timedelta(days=30)]
    rides = [r["moving_time_sec"] / 60 for r in names if r["type"] in RIDE_TYPES and r["moving_time_sec"]
             and r["day"] >= _today() - timedelta(days=30)]
    try:
        from core import progress
        emphasis = progress.emphasis()
    except Exception as e:
        logger.warning(f"Progress emphasis unavailable: {e}")
        emphasis = {}
    try:
        from core import gym_log
        lifts = {"lower": gym_log.prescription(True), "upper": gym_log.prescription(False)}
    except Exception as e:
        logger.warning(f"Gym log unavailable: {e}")
        lifts = {}
    lthr = (rows[0]["lthr"] if rows else None) or profile.get("fthr")
    try:
        from core import thresholds
        th = thresholds.current()
    except Exception as e:
        logger.warning(f"Thresholds unavailable: {e}")
        th = {}
    lt1_ride, lt1_run, cs = th.get("ride") or {}, th.get("run") or {}, th.get("cs") or {}
    return {"ftp": float(ftp) if ftp else None, "hr": [int(x) for x in hr[:4]],
            "lthr": int(float(lthr)) if lthr else None,
            "z2_top": thresholds.z2_top(float(ftp) if ftp else None, lt1_ride.get("watts")) if th else None,
            "lt1_run_hr": lt1_run.get("hr") if lt1_run.get("status") == "ok" else None,
            "cs": cs.get("cs") if cs.get("source") == "test" else None,
            "last_ftp_test": last_ftp, "last_run_test": last_run, "longest_run_min": max(recent) if recent else None,
            "longest_ride_min": max(rides) if rides else None, "lifts": lifts,
            "last_durability_test": last_dur, "weight": float(profile["weight_kg"]) if profile.get("weight_kg") else None,
            "levels": progression.levels(), "emphasis": emphasis}


def long_ride_minutes(longest: float | None, deload: bool, volume: bool = False) -> str:
    """The long ride: LONG_RIDE_STEP over the longest ride of the last 30 days (twice that while
    the progress check asks for more volume), within LONG_RIDE_BOUNDS; 75-90 min in a deload week."""
    if deload:
        return "75-90 min"
    lo, hi = LONG_RIDE_BOUNDS
    target = (longest or 0) + LONG_RIDE_STEP * (2 if volume else 1)
    m = int(min(max(target, lo), hi) // 15 * 15)
    return f"{m}-{m + 15} min"


def _levels(t: dict) -> dict:
    return t.get("levels") or progression.START_LEVEL


def _session_minutes(d: dict, wu: int, cd: int) -> int:
    """Warm-up + the reps with the easy time between + cool-down, in minutes, rounded to 5."""
    work = d["reps"] * d["on"] + (d["reps"] - 1) * d["off"]
    return int(round((wu * 60 + work + cd * 60) / 300) * 5)


def bike_type(info: dict, t: dict) -> str:
    """Which ladder (core/progression.py) the week's bike quality session uses: the plan's choice
    for the week, changed by the progress check's stimulus (core/progress.py) in Build weeks."""
    if info.get("_vo2_next"):
        return "vo2"
    typ = {"base_late": "tempo", "build_3": "threshold", "specific": "threshold"}.get(info.get("kind") or "",
                                                                                      "sweet_spot")
    emphasis = (t.get("emphasis") or {}).get("bike")
    if info.get("phase") in QUALITY_PHASES and not info.get("deload"):
        if emphasis == "vo2" and not info.get("_emphasis_used"):
            info["_emphasis_used"] = True   # one session of the week becomes VO2max
            return "vo2"
        if emphasis == "threshold" and typ == "sweet_spot":
            return "threshold"
    return typ


def run_type(info: dict, t: dict) -> str:
    """Which ladder the week's quality run uses (the plan's choice, or the progress check's stimulus)."""
    emphasis = (t.get("emphasis") or {}).get("run")
    if emphasis in ("run_tempo", "run_threshold", "run_hills"):
        return emphasis
    return {"build_1": "run_tempo", "build_3": "run_hills"}.get(info.get("kind") or "", "run_threshold")


def long_run_minutes(longest: float | None, deload: bool) -> str:
    """The long run: ~10% over the longest run of the last 30 days (75% of it in a deload week)."""
    if not longest:
        return "45-50 min" if deload else "60-75 min"
    lo, hi = LONG_RUN_BOUNDS
    target = longest * (0.75 if deload else LONG_RUN_GROWTH)
    m = int(min(max(target, lo), hi) // 5 * 5)
    return f"{m}-{m + 5} min"


def _z2(t: dict) -> float:
    """Top of Zone 2 as a share of FTP (core/thresholds.z2_top: just under LT1; 0.75 without it)."""
    return t.get("z2_top") or 0.75


def _easy_hr(t: dict) -> int:
    """Easy runs stay under the run LT1 when it's measured, else under the top of HR Z2."""
    return t.get("lt1_run_hr") or t["hr"][1]


# Sub-threshold runs (the core of the Norwegian method, without its double-threshold days): reps
# held just under the threshold - by heart rate 94-97% of LTHR, never above the cap - with short
# jog recoveries; the pace from critical speed (92-96% of CS) once a CS test has measured it.
SUB_T_LTHR = (0.94, 0.97)
SUB_T_CS = (0.92, 0.96)


def sub_threshold(t: dict) -> str:
    lthr = t.get("lthr") or t["hr"][3] + 1
    lo, hi = round(SUB_T_LTHR[0] * lthr), round(SUB_T_LTHR[1] * lthr)
    text = f"sub-threshold at {lo}-{hi} bpm (never above {hi}, controlled - it should feel comfortably hard)"
    if t.get("cs"):
        from core.thresholds import pace
        text += f", about {pace(t['cs'] * SUB_T_CS[1])}-{pace(t['cs'] * SUB_T_CS[0])}/km"
    return text


def _watt(t: dict, x: float) -> str:
    return f"{t['ftp'] * x:.0f} W" if t["ftp"] else f"{x * 100:.0f}% FTP"


def _w(t: dict, lo: float, hi: float) -> str:
    return f"{t['ftp'] * lo:.0f}-{t['ftp'] * hi:.0f} W" if t["ftp"] else f"{lo * 100:.0f}-{hi * 100:.0f}% FTP"


def _cap(minutes: str, day: dict) -> str:
    return f"{minutes}, at most {day['max_minutes']} min today" if day["max_minutes"] else minutes


def describe(kind: str, info: dict, t: dict, day: dict, first_ride: bool = False, first_run: bool = False,
             run_limit: str = "none", easy_only: bool = False) -> str:
    """The session's text with its targets. `easy_only` (an amber/red first day): no hard
    efforts inside endurance sessions."""
    text = _describe(kind, info, t, day, first_ride, first_run, run_limit, easy_only)
    if day["max_minutes"] and kind in ("bike_q", "run_q") and "at most" not in text:
        text += (f" - only {day['max_minutes']} min today: keep the main set, shorten the warm-up and "
                 "cool-down, drop a rep if it doesn't fit")
    return text


def durability_test_text(t: dict, day: dict) -> str:
    """Zone 2 until 15 kJ/kg of work, then 20 min all-out (core/durability.py measures it)."""
    from core.durability import LATE_KJ_PER_KG
    from core.nutrition import carbs_per_hour
    kj = round(LATE_KJ_PER_KG * (t.get("weight") or 72))
    z2_watts = 0.65 * (t.get("ftp") or 250)
    z2_min = int(round(kj * 1000 / z2_watts / 60 / 5) * 5)
    total = z2_min + 5 + 20 + 10
    return (f"Durability test (~{total} min): Zone 2 ({_w(t, 0.60, _z2(t) - 0.03)}) until {kj} kJ (15 kJ/kg, about "
            f"{z2_min} min), 5 min easy, then 20 min all-out, evenly paced; 10 min easy cool-down. Fuel "
            f"{carbs_per_hour('ride', total, True)} g carbs/h from the start. Name the activity 'Durability test'")


def _describe(kind: str, info: dict, t: dict, day: dict, first_ride: bool, first_run: bool, run_limit: str,
              easy_only: bool = False) -> str:
    wk, deload, phase = info.get("kind") or "", info.get("deload"), info.get("phase")
    z2, easy_hr = _w(t, 0.56, _z2(t)), _easy_hr(t)
    if kind == "bike_q":
        typ = bike_type(info, t)
        d = progression.dose(typ, _levels(t)[typ])
        rt, off, mins = progression.reps_text(d), d["off"] // 60, _session_minutes(d, 15, 10)
        if typ == "vo2":
            return (f"VO2max {rt} at {_w(t, 1.06, 1.20)}, equal easy recoveries; 15 min warm-up, "
                    f"10 min cool-down (~{mins} min)")
        if typ == "tempo":
            return (f"Tempo {rt} at {_w(t, 0.76, 0.87)}, {off} min easy between, inside a {max(75, mins + 10)} min "
                    "Zone 2 ride")
        if typ == "threshold":
            return f"Threshold {rt} at {_w(t, 0.95, 1.05)}, {off} min easy between (~{mins} min)"
        return f"Sweet spot {rt} at {_w(t, 0.88, 0.94)}, {off} min easy between (~{mins} min)"
    if kind == "long_ride":
        mins = long_ride_minutes(t.get("longest_ride_min"), deload, (t.get("emphasis") or {}).get("bike") == "volume")
        if info.get("_durability_test") and not easy_only:
            return durability_test_text(t, day)
        text = f"{_cap(mins, day)} in Zone 2 ({z2}), steady"
        if info.get("phase") in QUALITY_PHASES and not deload and not easy_only:
            text += (f"; in the last 40 min: 2x10 min sweet spot ({_w(t, 0.88, 0.94)}), 5 min easy between - "
                     "fatigue resistance (durability)")
        return text
    if kind == "ride":
        if deload:
            return f"{_cap('45-60 min', day)} Zone 1-2 ({_w(t, 0.50, 0.70)}), relaxed"
        extra = ""
        if first_ride and wk == "base_early":
            extra = ", with 6-8 x 15 s sprints in the middle"
        elif first_ride and wk == "base_late":
            extra = f", with 5 x 2 min hard ({_w(t, 1.06, 1.15)}) in the middle"
        return f"{_cap('60-75 min', day)} Zone 2 ({z2}), 85-95 rpm{extra}"
    if kind == "run_q":
        if run_limit != "none":
            return f"Easy run 35-40 min, HR under {easy_hr} (running is limited: no hard run this week)"
        typ = run_type(info, t)
        d = progression.dose(typ, _levels(t)[typ])
        rt, off = progression.reps_text(d), d["off"] // 60
        if typ == "run_tempo":
            main = f"Tempo {rt} at {t['hr'][1] + 1}-{t['hr'][2]} bpm, {off} min jog between"
        elif typ == "run_hills":
            main = f"Hills {rt} hard uphill, jog down"
        else:
            main = f"Threshold {rt} " + sub_threshold(t) + f", {off} min jog between"
        return (f"{main}; 10 min easy warm-up with strides, 8 min cool-down "
                f"(~{_session_minutes(d, 12, 8)} min)")
    if kind == "ftp_test":
        return (f"FTP test (20 min, ~70 min): warm-up as 4 steady steps of 4 min ({_watt(t, 0.55)}, "
                f"{_watt(t, 0.65)}, {_watt(t, 0.72)}, {_watt(t, 0.80)} - seated, with the chest strap: "
                "they measure your aerobic threshold, LT1), 3x1 min fast pedalling, 5 min hard, 10 min easy, then "
                "20 min all-out, evenly paced (start at about your FTP and build); 10 min cool-down. "
                "FTP = 95% of the 20-min power - set it in Intervals.icu. Record it on a device that logs the "
                "strap's beat-to-beat data (a bike computer; indoor apps often don't). Name the activity 'FTP test'")
    if kind == "run_test":
        return ("CS test (critical speed, ~60 min): 15 min easy with 4 strides; 3 min all-out; 20 min easy jog or "
                "walk (full recovery); 9 min all-out; 10 min easy cool-down. 'All-out' means the fastest pace you "
                "can hold for THAT effort's length, evenly paced - so the two are NOT the same pace: the 3 min is "
                "about a 1500 m race effort, 5-10% faster per km than the 9 min (about a 3 km race effort). "
                "Flat route or track, chest strap on. The coach reads critical speed from the gap between the two "
                "and sets your run paces. Name the activity 'CS test'")
    if kind == "long_run":
        if run_limit == "easy_short":
            return f"Easy run 30 min, HR under {easy_hr} (running is limited)"
        mins = long_run_minutes(t.get("longest_run_min"), deload)
        return f"{_cap(mins, day)} easy, HR under {easy_hr}, conversational"
    if kind == "run":
        mins = "30 min" if run_limit == "easy_short" else "35-45 min"
        strides = ", finish with 6 x 20 s strides" if first_run and phase == "Base" and run_limit == "none" else ""
        return f"{_cap(mins, day)} easy, HR under {easy_hr}{strides}"
    if kind == "gym_legs":
        if deload:
            return "Light full body 30 min, 2 sets, nothing heavy"
        base = ("Squat or trap-bar deadlift + split squat or lunge + calf raises, 3-4 sets of 4-8 reps "
                "(2 reps in reserve), 40-45 min - after the quality session, ideally 6+ h later")
        lifts = (t.get("lifts") or {}).get("lower")
        return f"{base}. {lifts}" if lifts else base
    if kind == "gym_upper":
        lifts = (t.get("lifts") or {}).get("upper")
        base = "Upper body + core 30-40 min, moderate (2-3 reps in reserve)"
        return f"{base}. {lifts}" if lifts else base
    return "Core + mobility 20-30 min"


# --- public API ---

def _today() -> date:
    return datetime.now(TZ).date()


# --- today's plan, kept once training has started ---
# Before anything is done today, today is laid out like any other day and the result is kept in
# TODAY_FILE. Once a session of today is done, today is no longer re-laid out: the sessions kept
# for today that aren't done yet stay on today (the gym after the VO2max), and the rest of the
# week is planned around them. Fallback when the file is missing: the workouts of today in
# state/workouts (what was on the dashboard/Intervals).
TODAY_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "plan_today.json")


def _load_today_plan(today: date) -> list[str] | None:
    try:
        with open(TODAY_FILE) as f:
            snap = json.load(f)
        if snap.get("date") == today.isoformat():
            return [k for k in snap.get("sessions", []) if k in SPORT]
    except (OSError, ValueError):
        pass
    try:
        from core import workouts
        stored = workouts._load(today)["workouts"]
        kept = [k for k, w in stored.items() if k in SPORT and w.get("status") != "skipped"]
        return kept or None
    except Exception:
        return None


def _save_today_plan(today: date, sessions: list[str]):
    try:
        with open(TODAY_FILE) as f:
            if json.load(f) == {"date": today.isoformat(), "sessions": sessions}:
                return
    except (OSError, ValueError):
        pass
    try:
        tmp = TODAY_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"date": today.isoformat(), "sessions": sessions}, f)
        os.replace(tmp, TODAY_FILE)
    except OSError as e:
        logger.warning(f"Could not keep today's plan: {e}")


def kinds_left(today: date, planned: list[str]) -> list[str]:
    """The kinds of `planned` (today's sessions) not done yet today."""
    monday = today - timedelta(days=today.weekday())
    return _still_today(planned, [d for d in _done(monday, today) if d["day"] == today])


def _still_today(planned: list[str], done_today: list[dict]) -> list[str]:
    """The sessions planned for today that aren't done yet. A done session takes the planned one
    of its sport (an easy ride instead of the VO2max still counts as today's ride); after any
    endurance session no second one is kept (one a day), the gym stays."""
    left = list(planned)
    for d in done_today:
        sport = SPORT.get(d["kind"])
        hit = d["kind"] if d["kind"] in left else next((k for k in left if SPORT[k] == sport), None)
        if hit:
            left.remove(hit)
    if any(d["kind"] in ENDURANCE for d in done_today):
        left = [k for k in left if SPORT[k] == "gym"]
    return left


def _freeze_ahead(days: list[dict], today: date, hard_before: set) -> dict:
    """Tomorrow, when it was locked the evening before (core/today.decide_evening): its sessions are
    kept as they were sent to Intervals.icu (off for the layout, counted for the week). A lock whose
    day's availability has changed since is ignored here: the morning check lays that day out again.
    Returns {date: {kind: locked session}}."""
    ahead = {}
    for day in days:
        if day["date"] != today + timedelta(days=1) or day.get("frozen"):
            continue
        lock = _lock(day["date"])
        if not lock:
            continue
        try:
            from core import today as today_plan
            if today_plan._availability_key(day["date"]) != lock.get("availability"):
                continue
        except Exception as e:
            logger.warning(f"Tomorrow's lock not checked against availability: {e}")
            continue
        kinds = [x["kind"] for x in lock["sessions"] if x["kind"] in SPORT]
        day.update(sessions=kinds, off_before=day["off"], off=True, frozen=True)
        if lock.get("max_minutes"):
            day["max_minutes"] = lock["max_minutes"]
        if any(k in HARD for k in kinds):
            hard_before.add(day["date"])
        ahead[day["date"]] = {x["kind"]: x for x in lock["sessions"] if x["kind"] in SPORT}
    return ahead


def _lock(today: date) -> dict | None:
    """Today's locked plan (core/today.py), once the morning check made it."""
    try:
        from core import today as today_plan   # lazy: core.today imports this module
        return today_plan.load(today)
    except Exception as e:
        logger.warning(f"Today's locked plan unreadable: {e}")
        return None


# --- return to training (core/periodization.return_status), applied to day 1 in code ---
# After a break or an illness the next session is easy (the coach's rule 6, now in the plan itself
# so the session the athlete gets doesn't depend on the model reading it).
EASY_RETURN = {"break", "long_break", "easing_back_in", "after_illness"}
RETURN_MAX_MINUTES = 60


def _return_status(today: date) -> dict:
    def compute():
        from core.db import get_connection
        from core.periodization import return_status, training_days
        avail = availability.context(today)
        sick = next((e for e in avail["entries"] if e["kind"] == "sick" and today.isoformat() in e["dates"]), None)
        conn = get_connection()
        try:
            days = training_days(conn, today - timedelta(days=60))
        finally:
            conn.close()
        return return_status(days, today, date.fromisoformat(sick["until"]) if sick else None,
                             date.fromisoformat(avail["illness_ended"]) if avail.get("illness_ended") else None)
    try:
        return cached(f"return_status_{today}", 300, compute)
    except Exception as e:
        logger.warning(f"Return to training unavailable: {e}")
        return {}


# --- the weather (core/training_weather.py) ---
WEATHER_LONG_RIDE_MIN = 150   # the window a long ride needs, for the weekend choice


def _session_min(s: dict) -> int:
    """A session's length from its text (the biggest "N min" / "N-M min"), else what its kind needs."""
    found = [int(b or a) for a, b in MINUTES_RE.findall(s.get("detail") or "")]
    return max(found) if found else NEEDS.get(s["kind"], 60)


def _day_weather(d: date, sessions: list[dict]) -> dict | None:
    """The outlook for the day's outdoor session (the first ride or run): {verdict, text, ...}."""
    s = next((x for x in sessions if x["sport"] in ("ride", "run")), None)
    if not s or s["kind"] in TESTS:
        return None
    try:
        from core import training_weather
        o = training_weather.outlook(d, s["sport"], _session_min(s))
        return o and {k: o.get(k) for k in ("verdict", "text", "reasons", "kit", "from", "to")} | {"sport": s["sport"]}
    except Exception as e:
        logger.warning(f"Weather for {d} unavailable: {e}")
        return None


def _weather_weekend(days: list[dict], hard_before: set, today: date) -> dict:
    """Swaps a weekend's two days when the long ride's day is clearly bad and the other clearly good
    (core/training_weather.weekend_move), if no hard days end up back to back and neither day is
    pinned, off, limited below a long ride or already fixed. Returns {new day of the long ride: why}."""
    try:
        from core import training_weather as tw
    except Exception:
        return {}
    by_date = {d["date"]: d for d in days}

    def hard(day: date, swapped: dict) -> bool:
        ks = swapped.get(day, by_date[day]["sessions"] if day in by_date else None)
        if ks is None:
            return day in hard_before
        return any(k in HARD and SPORT[k] != "gym" for k in ks)

    moved = {}
    for sat in [d for d in days if d["date"].weekday() == 5]:
        sun = by_date.get(sat["date"] + timedelta(days=1))
        if not sun or (sat["date"] - today).days > tw.HORIZON_DAYS:
            continue
        long_day = sat if "long_ride" in sat["sessions"] else sun if "long_ride" in sun["sessions"] else None
        other = sun if long_day is sat else sat
        if not long_day or any(x["off"] or x["pin"] or x.get("frozen") for x in (sat, sun)) \
                or (other["max_minutes"] and other["max_minutes"] < NEEDS["long_ride"]) \
                or any(SPORT[k] in other.get("without", ()) for k in long_day["sessions"]) \
                or any(SPORT[k] in long_day.get("without", ()) for k in other["sessions"]):
            continue
        try:
            m = tw.weekend_move(sat["date"], sun["date"], long_day["date"], WEATHER_LONG_RIDE_MIN)
        except Exception as e:
            logger.warning(f"Weekend weather check failed: {e}")
            continue
        if not m:
            continue
        swapped = {sat["date"]: list(sun["sessions"]), sun["date"]: list(sat["sessions"])}
        fri, mon = sat["date"] - timedelta(days=1), sun["date"] + timedelta(days=1)
        if any(hard(a, swapped) and hard(b, swapped) for a, b in ((fri, sat["date"]), (sat["date"], sun["date"]),
                                                                  (sun["date"], mon))):
            logger.info(f"Weekend weather move {long_day['date']} -> {m['to']} skipped: hard days back to back.")
            continue
        sat["sessions"], sun["sessions"] = swapped[sat["date"]], swapped[sun["date"]]
        moved[m["to"]] = m["why"]
        if not m["kept"]:
            tw.save_move(long_day["date"].isoformat(), m["to"].isoformat(), m["why"])
            logger.info(f"Long ride {m['why']}")
    return moved


def build(today: date | None = None, readiness: dict | None = None, use_lock: bool = True) -> dict:
    """The next 7 days. `readiness` (core/readiness) shapes day 1; fetched when not given.
    Today's locked plan (core/today.py) is kept as it is unless use_lock=False (the lock itself
    is made from that)."""
    today = today or _today()
    if readiness is None:
        try:
            from core.readiness import current_readiness
            readiness = current_readiness()
        except Exception as e:
            logger.warning(f"Readiness unavailable for the schedule: {e}")
            readiness = {}
    level = readiness.get("level", "green")
    run_limit = (readiness.get("running") or {}).get("limit", "none")
    avail = availability.load()   # housekeeping always with the real date - never a test date

    this_monday = today - timedelta(days=today.weekday())
    done_week = _done(this_monday, today)
    done_today = [d for d in done_week if d["day"] == today]
    trained_today = any(d["kind"] in ENDURANCE for d in done_today)
    # Training has started today: today keeps what was planned for it and isn't re-laid out.
    lock = _lock(today) if use_lock else None
    if lock is not None:
        # The morning decision holds: today keeps its sessions (minus what's done) and its text.
        planned_today = [x["kind"] for x in lock["sessions"] if x["kind"] in SPORT]
    else:
        planned_today = _load_today_plan(today) if done_today else None
    keep_today = _still_today(planned_today, done_today) if planned_today is not None else None
    if keep_today is not None and availability.day_status(today, avail) and \
            availability.day_status(today, avail)["kind"] in availability.NO_TRAINING:
        keep_today = None
    if keep_today:
        # A sport today is without (restricted, e.g. "I won't manage the gym today") leaves the kept day
        # too (2026-12-21: heavy legs stayed on the dashboard and Intervals.icu after "no gym today").
        no = availability.without(today, avail)
        keep_today = [k for k in keep_today if SPORT[k] not in no]
    if keep_today is not None:
        start = today
    else:
        start = today + timedelta(days=1) if trained_today else today
    # The last week in the window is laid out in full, so its long sessions still find the weekend;
    # only the first DAYS days are shown.
    last = start + timedelta(days=DAYS - 1)
    days = _days(start, avail, (last + timedelta(days=6 - last.weekday()) - start).days + 1)
    yesterday = start - timedelta(days=1)
    hard_before = {d["day"] for d in done_week if d["kind"] in HARD and d["day"] >= yesterday}
    if trained_today and any(d["kind"] in HARD for d in done_today):
        hard_before.add(today)
    real_today = _today()
    if today == real_today + timedelta(days=1):
        # Laid out the evening before (core/today.decide_evening): today's planned hard session counts
        # even if it isn't done (or synced) yet - and even across a Monday, where done_week starts afresh.
        tonight = _lock(real_today)
        if tonight and any(x["kind"] in HARD for x in tonight["sessions"]):
            hard_before.add(real_today)
        hard_before |= {d["day"] for d in _done(real_today, real_today) if d["kind"] in HARD}
    frozen = None
    if keep_today is not None:
        # Today is fixed: off for the layout (nothing new goes on it), its sessions count for the week.
        frozen = days[0]
        frozen.update(sessions=list(keep_today), off=True, frozen=True)
        if lock is not None and lock.get("max_minutes"):   # e.g. red: at most 45 min, kept with the lock
            frozen["max_minutes"] = lock["max_minutes"]
        if any(d["kind"] in HARD for d in done_today) or any(k in HARD for k in keep_today):
            hard_before.add(today)
    ahead = _freeze_ahead(days, today, hard_before)
    first = next((d for d in days if not d["off"]), None)
    if first and any(a < first["date"] for a in ahead):
        first = None   # the next day to train is locked already: readiness shaped it then
    no_hard = {first["date"]} if first and level == "red" else set()
    if first and level == "red" and not first["pin"]:
        # Red: day 1 is a short easy session or rest - nothing hard, nothing long.
        first["max_minutes"] = min(first["max_minutes"] or 45, 45)
        first["status"] = first["status"] if first["status"] != "available" else "red readiness"
    back = _return_status(today) if first else {}
    stage = back.get("stage")
    if first and stage in EASY_RETURN | {"short_break"} and not first["pin"]:
        # Back after a break or an illness: day 1 easy (and short, unless it's a short break).
        no_hard.add(first["date"])
        if stage in EASY_RETURN:
            first["max_minutes"] = min(first["max_minutes"] or RETURN_MAX_MINUTES, RETURN_MAX_MINUTES)

    # Pinned sessions take their day first (and a pinned hard one counts for the spacing).
    for day in days:
        if day["pin"] and not day["off"] and not day.get("frozen"):
            day["pinned"] = dict(day["pin_parts"])   # {kind: its part of the text}
            day["sessions"] += list(day["pinned"])
            if any(k in HARD for k in day["pinned"]):
                hard_before.add(day["date"])

    t = _targets()
    weeks, dropped = [], []
    for monday in sorted({d["date"] - timedelta(days=d["date"].weekday()) for d in days}):
        seg = [d for d in days if monday <= d["date"] < monday + timedelta(days=7)]
        done = done_week if monday == this_monday else []
        info, todo = _todo(monday, done)
        for day in seg:  # a pinned session counts towards the week
            for k in day["sessions"]:
                alt = {"bike_q": ["bike_q", "ride", "long_ride"], "run_q": ["run_q", "run", "long_run"],
                       "ftp_test": ["ftp_test", "bike_q", "ride", "long_ride"],
                       "run_test": ["run_test", "run_q", "run", "long_run"]}.get(k, [k])
                hit = next((x for x in alt if x in todo), None) or next(
                    (x for x in todo if SPORT[x] == SPORT[k]), None)
                if hit:
                    todo.remove(hit)
        if run_limit != "none":
            todo = ["run" if k == "run_q" else k for k in todo]
        week_level = level if monday == this_monday else "green"
        late = frozenset()
        planned_tests = testing.week_tests(monday, _week_meta, {"ftp_test": t.get("last_ftp_test"),
                                                                "run_test": t.get("last_run_test")}, today)
        pinned_tests = {k for d in seg for k in d.get("pinned", {}) if k in TESTS}
        for test, reason in planned_tests[:1]:   # one test a week (the calendar already spaces them)
            if pinned_tests:                     # the athlete pinned one: that is the week's test
                break
            if _test_ok(test, max(monday, today), run_limit, avail, days) and _add_test(test, todo):
                info["_test"] = (test, reason)
                if reason == "end_of_recovery":
                    late = frozenset({test})
            elif not any(test in d["sessions"] for d in days):   # (already planned earlier: not held)
                info["_test_held"] = (test, _test_hold(test, max(monday, today), run_limit, avail, readiness))
        if not info.get("_test") and "long_ride" in todo and \
                _durability_test_due(max(monday, today), t, info, week_level, avail):
            info["_durability_test"] = True
        # A test needs fresh legs: not on an amber/red first day (later days of the week are fine).
        no_test = frozenset({first["date"]}) if first and level != "green" else frozenset()
        trial = [dict(d, sessions=list(d["sessions"])) for d in seg] if no_test and info.get("_test") else None
        lost = _layout(seg, todo, hard_before, no_hard, no_test, late)
        dropped += [(monday, k) for k in lost]
        if info.get("_test") and info["_test"][0] in lost:
            test = info.pop("_test")[0]
            # Lost only to the amber first day (2026-12-22: the long ride done, amber after it, the
            # 45-min days too short for it): readiness held it, there was room.
            fresh = trial is not None and test not in _layout(trial, list(todo), hard_before, no_hard,
                                                              frozenset(), late)
            info["_test_held"] = (test, f"readiness is {level} - a test needs fresh legs" if fresh
                                  else "no room left this week")
        hard_before |= {d["date"] for d in seg if any(s in HARD for s in d["sessions"])}
        info["monday"] = monday
        weeks.append(info)
    weather_moved = _weather_weekend(days, hard_before, today)
    for day in days:
        if day["date"] in ahead:
            day["off"] = day.pop("off_before")
    if frozen:
        frozen["off"] = False
    elif days and days[0]["date"] == today and not done_today:
        _save_today_plan(today, list(days[0]["sessions"]))

    locked = {x["kind"]: x for x in lock["sessions"]} if lock and frozen else {}
    return_note = {"short_break": "back after a few days off: endurance first, intervals from the next session",
                   **{k: "easing back in: easy Zone 1-2, shorter (return to training)" for k in EASY_RETURN}
                   }.get(stage) if first and not first["pin"] else None
    out_days, seen = [], set()
    for day in days[:DAYS]:
        monday = day["date"] - timedelta(days=day["date"].weekday())
        info = next(w for w in weeks if w["monday"] == monday)
        sessions = []
        for k in sorted(day["sessions"], key=lambda k: SPORT[k] == "gym"):
            pinned = k in day.get("pinned", {})
            if k == "bike_q" and not pinned:
                info["_vo2_next"] = info.get("vo2_left", 0) > 0
                info["vo2_left"] = max(0, info.get("vo2_left", 0) - 1)
            first_ride = k == "ride" and (monday, "ride") not in seen
            first_run = k == "run" and (monday, "run") not in seen
            seen |= {(monday, k)}
            day_lock = locked if day is frozen else ahead.get(day["date"], {})
            if k in day_lock:      # the locked session (this morning's, or tomorrow's from last evening), word for word
                x = day_lock[k]
                sessions.append({"kind": k, "sport": SPORT[k], "title": x["title"], "detail": x["detail"],
                                 "hard": k in HARD, "key": k in KEY_WEIGHT, "pinned": bool(x.get("pinned")),
                                 "note": x.get("note"), "adjust": x.get("adjust")})
                continue
            detail = day["pinned"][k] if pinned else describe(k, info, t, day, first_ride, first_run, run_limit,
                                                        easy_only=day is first and (level != "green"
                                                                                    or stage in EASY_RETURN))
            note = adjust = None
            if day is first and level in ("amber", "red") and pinned and k in TESTS:
                note = AMBER_TEST_NOTE if level == "amber" else RED_TEST_NOTE   # a test isn't trimmed
            elif day is first and level == "amber" and pinned and day.get("pin_as_is"):
                note = AMBER_AS_IS_NOTE if SPORT[k] != "gym" else None   # the athlete's call today: as written
            elif day is first and level == "amber" and SPORT[k] != "gym":
                if k in HARD:            # pinned too: the trim goes into the text the workout is built from
                    detail, change = amber_text(detail)
                    note = AMBER_HARD_NOTE.format(change=change) if change else AMBER_HARD_NOTE_KEPT
                    adjust = "amber"
                elif not pinned:         # ~20% shorter, written into the text the workout is built from
                    detail, change = amber_easy_text(detail)
                    note = (f"amber readiness: ~20% shorter ({change}), start with the warm-up test" if change
                            else AMBER_EASY_NOTE)
                    adjust = "amber"
            elif day is first and level == "amber" and k == "gym_legs":
                note, adjust = AMBER_GYM_NOTE, "amber"
            if day is first and level == "red" and not pinned:
                note = "red readiness: keep it easy and short, or rest"
            if day is frozen and level == "red":
                note = "red readiness: keep it easy and short, or rest"
            elif day is frozen and level == "amber" and k in HARD:
                note = "amber readiness: keep it ~20% lighter"
            if day is first and return_note and SPORT[k] != "gym" and not note:
                note = return_note
            title = "Gym - light full body" if k == "gym_legs" and info.get("deload") else TITLES[k]
            if pinned and SPORT[k] == "gym" and PIN_LIGHT.search(detail):
                title = "Gym - light full body" if LEG_WORDS.search(detail) else "Gym - light"
            if k == "ftp_test" and pinned and RAMP_RE.search(detail):
                title = "FTP ramp test"
            if k == "long_ride" and day["date"] in weather_moved:
                note = "; ".join(x for x in (note, weather_moved[day["date"]]) if x)
            sessions.append({"kind": k, "sport": SPORT[k], "title": title, "detail": detail,
                             "hard": k in HARD, "key": k in KEY_WEIGHT, "pinned": pinned, "note": note,
                             "adjust": adjust})
        out_days.append({
            "date": day["date"].isoformat(), "weekday": WEEKDAY[day["date"].weekday()],
            "status": day["status"], "max_minutes": day["max_minutes"],
            "without": sorted(day.get("without") or []),
            "sessions": sessions, "rest": not day["off"] and not sessions,
            "weather": _day_weather(day["date"], sessions),
        })
    _add_daily_fuel(out_days, t.get("weight"))
    return {
        "generated": datetime.now(TZ).isoformat(timespec="minutes"),
        "focus": get_focus()["mode"],
        "readiness": level,
        "running_limit": run_limit,
        "locked": bool(lock),
        "return_to_training": stage,
        "done_today": [f"{TITLES[d['kind']]} ({d['name']})" for d in done_today],
        "planned_done": [{"date": d["day"].isoformat(), "session": TITLES[d["kind"]], "compliance": d["compliance"]}
                         for d in done_week if d.get("compliance") is not None],
        "weeks": [{"monday": w["monday"].isoformat(), "phase": w.get("phase"), "deload": w.get("deload"),
                   "mix": w.get("mix"), "test": _week_test(w, days)} for w in weeks],
        "days": out_days,
        "dropped": [{"week": m.isoformat(), "session": TITLES[k]} for m, k in dropped],
    }


def _week_test(info: dict, days: list[dict]) -> dict | None:
    """The week's test as the plan decided it: {test, planned} or {test, held: why}; a pinned test
    counts as planned. None: no test this week (the calendar may still project one later)."""
    monday = info["monday"]
    week = [d for d in days if monday <= d["date"] <= monday + timedelta(days=6)]
    placed = next((k for d in week for k in d["sessions"] if k in TESTS), None)
    if placed:
        return {"test": placed, "planned": True}
    if info.get("_test_held"):
        test, why = info["_test_held"]
        return {"test": test, "planned": False, "held": why}
    return None


def _add_daily_fuel(out_days: list[dict], weight: float | None):
    """Each training day gets its carbs and protein for the whole day (core/nutrition.daily_carbs)."""
    from core import energy
    from core.nutrition import daily_carbs, session_minutes
    low = energy.low_energy()

    def load(d):
        return [{"sport": s["sport"], "hard": s["hard"] or s["kind"] in ("ftp_test", "run_test"),
                 "minutes": session_minutes(s["detail"], s["kind"], d["max_minutes"], NEEDS.get(s["kind"], 45))}
                for s in d["sessions"]]
    for i, d in enumerate(out_days):
        if d["status"] in availability.NO_TRAINING:
            d["fuel"] = None
            continue
        nxt = load(out_days[i + 1]) if i + 1 < len(out_days) else None
        d["fuel"] = daily_carbs(load(d), weight, nxt, low)


def week_ahead(today: date | None = None) -> dict:
    """build(), cached for a minute (the dashboard, chat context and briefing all read it)."""
    return cached("week_ahead", 60, lambda: build(today))


def summary(plan: dict | None = None) -> str:
    """Plain text for LLM prompts and Telegram."""
    plan = plan or week_ahead()
    lines = []
    for d in plan["days"]:
        head = f"{d['weekday']} {d['date']}"
        if d["status"] in availability.NO_TRAINING:
            lines.append(f"{head}: no training ({d['status']})")
        elif d["rest"]:
            lines.append(f"{head}: rest" + _no_text(d, " [no {}]"))
        else:
            limit = (f" [max {d['max_minutes']} min]" if d["max_minutes"] else "") + _no_text(d, " [no {}]")
            parts = [session_text(s, " (pinned)" if s["pinned"] else "")
                     + (f" - {s['note']}" if s["note"] else "") for s in d["sessions"]]
            lines.append(f"{head}{limit}: " + " + ".join(parts))
    if plan["dropped"]:
        lines.append("Dropped (no room this week): " + ", ".join(x["session"] for x in plan["dropped"]))
    if plan.get("planned_done"):
        lines.append("Pushed workouts done this week (Intervals.icu compliance): " + ", ".join(
            f"{x['date']} {x['session']} {x['compliance']:.0f}%" for x in plan["planned_done"]))
    return "\n".join(lines)


EMOJI = {"ride": "🚴", "run": "🏃", "gym": "🏋️"}
NO_WORD = {"ride": "bike", "run": "running", "gym": "gym"}


def _no_text(d: dict, fmt: str) -> str:
    """" [no bike]" for a day without some sports (availability 'restricted')."""
    return fmt.format("/".join(NO_WORD[x] for x in d.get("without") or [])) if d.get("without") else ""


def markdown(plan: dict | None = None) -> str:
    """The next 7 days for Telegram."""
    plan = plan or week_ahead()
    lines = ["**Next 7 days**" + (f" (readiness {plan['readiness']})" if plan["readiness"] != "green" else "")]
    for d in plan["days"]:
        head = f"**{d['weekday']} {d['date'][8:]}.{d['date'][5:7]}.**"
        if d["status"] in availability.NO_TRAINING:
            lines.append(f"{head} - no training ({d['status']})")
            continue
        fuel = f"🍝 {d['fuel']['text']}" if d.get("fuel") else None
        if d["rest"]:
            lines.append(f"{head} - rest" + _no_text(d, " (no {})"))
            if fuel:
                lines.append(fuel)
            continue
        limit = (f" (max {d['max_minutes']} min)" if d["max_minutes"] else "") + _no_text(d, " (no {})")
        lines.append(f"{head}{limit}")
        for s in d["sessions"]:
            tag = " 📌" if s["pinned"] else " 🔥" if s["hard"] and s["sport"] != "gym" else ""
            lines.append(f"{EMOJI[s['sport']]} {session_text(s, tag)}"
                         + (f" _({s['note']})_" if s["note"] else ""))
        if d.get("weather"):
            lines.append(d["weather"]["text"])
        if fuel:
            lines.append(fuel)
    if plan["dropped"]:
        lines.append("_Dropped for lack of days: " + ", ".join(x["session"] for x in plan["dropped"]) + "._")
    try:
        shown = {(s["kind"], d["date"]) for d in plan["days"] for s in d["sessions"]}

        def visible(x):
            week = [(date.fromisoformat(x["week"]) + timedelta(days=i)).isoformat() for i in range(7)]
            return any((x["test"], d) in shown for d in week)
        held = [w["test"] for w in plan["weeks"][:1] if (w.get("test") or {}).get("held")]
        for t in held:
            lines.append(f"🧪 {testing.TITLE[t['test']]} held this week: {t['held']}.")
        nxt = [x for x in testing.calendar(8) if not visible(x)
               and not any(x["test"] == t["test"] and x["week"] == plan["weeks"][0]["monday"] for t in held)][:2]
        if nxt:
            lines.append("🧪 Next tests: " + "; ".join(f"{x['title']} week of {x['week'][8:]}.{x['week'][5:7]}."
                                                       for x in nxt))
    except Exception as e:
        logger.warning(f"Test calendar unavailable: {e}")
    lines.append("_It re-plans itself after every sync: a missed session moves or the filler drops._")
    return "\n".join(lines)
