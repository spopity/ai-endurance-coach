"""
The last 7 days: what the plan asked for on each day, against what was done (the dashboard's
"Last 7 days" card, next to "Next 7 days").

Where the plan of a past day comes from, in this order:
- state/today/<date>.json (core/today.py): the day's locked plan, its last version (kept since
  2026-12-03);
- state/workouts/<date>.json (core/workouts.py): the workouts pushed to Intervals.icu, or skipped
  (kept since 2026-11-23; a queued one never went out and may have moved, so it doesn't count);
- neither: "no plan on record" - what was done is listed without a grade.

How a planned session is set against the activities of its day (core/schedule._done):
1. pushed to Intervals.icu and the activity paired with it: Intervals.icu's compliance %;
2. else an activity of the same kind, then one of the same sport (all of that sport when it is the
   day's only session of the sport): its minutes against the planned
   minutes (anywhere inside the planned range is 100%); a session with no minutes in its text (an
   interval session that wasn't pushed) counts as done when an activity of its sport was done;
3. nothing of its sport: skipped.
A hard session matched only by sport with nothing hard done is "easier". Activities left over are
"extra".

Grades (the colours of the card): done 80-130%, more >130%, partial 50-79%, short 1-49%,
skipped 0, easier (see above); pending for a session of today not done yet. Today is shown once
something was done today (the 7 days end today then, instead of yesterday). 80% is the same line core/schedule uses to count a pushed
workout as done.
"""
import re
from datetime import date, timedelta

from core import today as today_plan
from core import workouts
from core.availability import NO_TRAINING
from core.schedule import HARD, REPS_RE, SESSION_TOTAL_RE, SPORT, TITLES, _done

DAYS = 7
DONE_PCT = workouts.COMPLETED_PCT
MORE_PCT = 130
PARTIAL_PCT = 50
# "60-75 min", "45 min" - not the "10 min" of "3x10 min" (a rep, not the session).
MINUTES_RE = re.compile(r"(?<![x×\d])(\d+)(?:-(\d+))? min\b")


def grade(pct: float | None) -> str:
    if pct is None:
        return "done"
    if pct > MORE_PCT:
        return "more"
    if pct >= DONE_PCT:
        return "done"
    if pct >= PARTIAL_PCT:
        return "partial"
    return "short" if pct > 0 else "skipped"


def planned_minutes(detail: str | None, workout: dict | None = None) -> tuple[int, int] | None:
    """The planned range in minutes: from the session's text ("60-75 min ...", an interval session's
    "(~65 min)"), else the pushed workout's length. The "5 min easy between" of an interval session
    is not its length: only minutes written before the reps count."""
    detail = detail or ""
    m = SESSION_TOTAL_RE.search(detail)
    if m:
        return int(m.group(1)), int(m.group(1))
    m, reps = MINUTES_RE.search(detail), REPS_RE.search(detail)
    if m and not (reps and reps.start() < m.start()):
        lo = int(m.group(1))
        return lo, int(m.group(2) or lo)
    if workout and workout.get("moving_time_sec"):
        mins = round(workout["moving_time_sec"] / 60)
        return mins, mins
    return None


def minutes_pct(done: float, planned: tuple[int, int]) -> float:
    lo, hi = planned
    if done < lo:
        return round(100 * done / lo) if lo else 100.0
    if done > hi:
        return round(100 * done / hi) if hi else 100.0
    return 100.0


def _plan(d: date) -> dict:
    """{source, status, sessions} of a past day; source None when nothing was kept."""
    pushed = workouts._load(d).get("workouts", {})
    lock = today_plan.load(d)
    if lock and (lock.get("sessions") or lock.get("status") != "done"):
        return {"source": "plan", "status": lock.get("status") or "available", "version": lock.get("version"),
                "sessions": lock.get("sessions") or [], "pushed": pushed}
    if lock:   # decided after the day's training was already done
        return {"source": "plan", "status": "done", "sessions": [], "pushed": pushed}
    sessions = [{"kind": k, "sport": w.get("sport") or SPORT.get(k), "title": w.get("title") or TITLES.get(k, k),
                 "detail": w.get("plan_detail") or "", "hard": k in HARD}
                for k, w in pushed.items() if w.get("status") in ("pushed", "skipped")]
    if sessions:
        return {"source": "workouts", "status": "available", "sessions": sessions, "pushed": pushed}
    return {"source": None, "status": None, "sessions": [], "pushed": pushed}


def _activity(a: dict) -> dict:
    return {"name": a.get("name"), "sport": a.get("sport"), "minutes": a.get("minutes"),
            "kind": a.get("kind"), "as": TITLES.get(a.get("kind"), a.get("kind"))}


def match_day(sessions: list[dict], pushed: dict, acts: list[dict]) -> tuple[list[dict], list[dict]]:
    """(the planned sessions with what was done and a grade, the activities left over)."""
    out = [{"kind": s["kind"], "sport": s.get("sport") or SPORT.get(s["kind"]), "title": s.get("title"),
            "detail": s.get("detail") or "", "hard": bool(s.get("hard") or s["kind"] in HARD),
            "done": [], "pct": None, "grade": "skipped", "how": None} for s in sessions]
    left = list(acts)

    def take(row, found, how, pct=None):
        for a in found:
            left.remove(a)
        row["done"] = [_activity(a) for a in found]
        row["how"] = how
        mins = sum(a.get("minutes") or 0 for a in found)
        w = pushed.get(row["kind"]) or {}
        if how == "intervals" and w.get("moving_time_sec"):   # the % is of the workout as pushed
            planned = (round(w["moving_time_sec"] / 60),) * 2
        else:
            planned = planned_minutes(row["detail"], w)
        row["planned_min"] = list(planned) if planned else None
        if pct is None and planned:
            pct = minutes_pct(mins, planned)
        row["pct"] = pct
        row["grade"] = grade(pct)
        if (how == "sport" and row["hard"] and not any(a.get("kind") in HARD for a in found)
                and row["grade"] in ("done", "more", "partial")):
            row["grade"] = "easier"

    # 1. paired with the pushed workout on Intervals.icu
    for row in out:
        ev = (pushed.get(row["kind"]) or {}).get("event_id")
        a = next((a for a in left if ev and a.get("event") == int(ev)), None)
        if a:
            take(row, [a], "intervals", a.get("pct"))
    # 2. the same kind of session - with the rest of that sport when it's the day's only session of
    #    the sport (a ride saved as two files, a ride and a cool-down spin)
    for row in out:
        if not row["how"]:
            a = next((a for a in left if a.get("kind") == row["kind"]), None)
            if a:
                alone = sum(r["sport"] == row["sport"] for r in out) == 1
                take(row, [a] + ([x for x in left if x is not a and x.get("sport") == row["sport"]] if alone else []), "kind")
    # 3. the same sport: everything of that sport when it's the only session of the sport left
    for row in out:
        if row["how"]:
            continue
        same = [a for a in left if a.get("sport") == row["sport"]]
        if not same:
            continue
        rivals = [r for r in out if not r["how"] and r["sport"] == row["sport"]]
        take(row, same if len(rivals) == 1 else same[:1], "sport")
    for row in out:
        if not row["how"]:
            planned = planned_minutes(row["detail"], pushed.get(row["kind"]))
            row["planned_min"] = list(planned) if planned else None
            row["pct"] = 0
    return out, [_activity(a) for a in left]


def build(today: date | None = None) -> dict:
    """The 7 days before today - or up to today once something was done today (the window moves
    one day on; a session of today not done yet is "pending", not skipped)."""
    today = today or today_plan.local_today()
    done = _done(today - timedelta(days=DAYS), today)
    with_today = any(a["day"] == today for a in done)
    start = today - timedelta(days=DAYS - 1 if with_today else DAYS)
    days, counts = [], {}
    for i in range(DAYS):
        d = start + timedelta(days=i)
        plan = _plan(d)
        acts = [a for a in done if a["day"] == d]
        if plan["status"] == "done" and not plan["sessions"]:   # all done before the plan was decided
            sessions = [{"kind": a.get("kind"), "sport": a.get("sport"), "title": TITLES.get(a.get("kind"), a.get("kind")),
                         "detail": "", "hard": a.get("kind") in HARD, "done": [_activity(a)], "pct": None,
                         "grade": "done", "how": "kind", "planned_min": None} for a in acts]
            extra = []
        elif plan["source"]:
            sessions, extra = match_day(plan["sessions"], plan["pushed"], acts)
            if d == today:
                for s_ in sessions:
                    if not s_["how"]:
                        s_.update(grade="pending", pct=None)
        else:
            sessions, extra = [], [_activity(a) for a in acts]
        for s in sessions:
            counts[s["grade"]] = counts.get(s["grade"], 0) + 1
        days.append({"date": d.isoformat(), "weekday": f"{d:%a}", "today": d == today, "source": plan["source"],
                     "status": plan["status"], "off": plan["status"] in NO_TRAINING and not sessions,
                     "sessions": sessions, "extra": extra,
                     "minutes_done": sum(a.get("minutes") or 0 for a in acts)})
    planned = sum(counts.values())
    return {"from": start.isoformat(), "to": days[-1]["date"], "days": days,
            "counts": counts, "planned": planned,
            "done": counts.get("done", 0) + counts.get("more", 0),
            "extra": sum(len(d["extra"]) for d in days)}
