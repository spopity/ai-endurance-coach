"""
Self-healing (2026-12-19, the athlete's request): checks that find what has quietly gone wrong and
fix what is safe to fix, every 10 minutes (scripts/self_heal.py, ai-coach-heal.timer).

What it checks, and what it does:
- The Intervals.icu calendar (yesterday, today and tomorrow) against the workouts we pushed
  (core/workouts.py):
  - a workout deleted there: marked skipped here (as the Remove button does), so no later update
    quietly puts it back; you're told;
  - the same workout there twice: the extra copies deleted;
  - our workout there with a new event id (re-created): followed;
  - a push that failed - today's queued workout after the morning check, tomorrow's after the 21:05
    evening lock: pushed again;
  - a workout the day's locked plan dropped (a skip, a changed availability), not done and not paired
    with an activity there: deleted, and you're told (2026-12-19: a skipped gym session stayed on
    Intervals.icu; core/workouts.remove_dropped now does it when the plan changes - this is the net);
  - our workout there that the plan no longer has, on a day without a lock: you're told (nothing
    deleted);
  - our workout there (today, tomorrow; not done) whose steps don't match its name or the plan - a
    rep lost (2026-12-24: "2x12" sent with one rep): built again from the plan and sent; you're told.
- After a new activity: it is in the database, has its Last workout review, its best efforts
  (core/bests.py), its next session and its Strava note. A missing step is run again.
- Stuck work: a database session idle inside a transaction for 10+ min (it can hold locks) is
  ended, a query running 30+ min is cancelled; notifications held overnight still unsent after
  07:15 are sent; a timer that stopped or a job running for hours is reported.
- Hangs: the dashboard answers /healthz, the Telegram bot's heartbeat (state/heal/telegram) is
  fresh, and a restart by the systemd watchdog (core/watchdog.py) is reported.

The rules:
- Fix silently what is only derived (review, records, next session, a sync); fix and tell what
  touches Intervals.icu; only tell what would change training or delete something of yours.
- Check again after a fix; if it didn't take, report it instead of retrying.
- A fix that keeps coming back is a bug: the same kind of fix needed more than REPEAT_LIMIT times in
  REPEAT_DAYS days is not done again - it is reported as a bug, once, to be fixed in the code.
- A problem is told once while it lasts, and not again within a day if it comes back
  (state/heal/state.json); messages go through core/notify.py, so nothing arrives between 22:00
  and 07:00.
- Every fix is logged in state/heal/repairs.jsonl.
"""
import json
import logging
import os
import subprocess
import time
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("AI_COACH_V1.heal")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state", "heal")
STATE_PATH = os.path.join(STATE_DIR, "state.json")
REPAIRS = os.path.join(STATE_DIR, "repairs.jsonl")
HEARTBEAT = os.path.join(STATE_DIR, "telegram")

REPEAT_LIMIT = 2          # the third fix of a kind within REPEAT_DAYS is reported as a bug instead
REPEAT_DAYS = 7
PUSH_GRACE_MIN = 15       # after the morning check / evening lock before a missing push counts
MISSING_GRACE_MIN = 40    # an activity on Intervals.icu, not in the database, for this long (sync: 30 min)
SESSIONS_SETTLED_MIN = 75  # after import before missing intervals count (core/session_analysis.py)
SETTLED_MIN = 45          # after import before a missing review / best efforts / next session counts
NOTE_LATE_MIN = 120       # a Strava note still unposted this long after import
IDLE_TX_MIN = 10
LONG_QUERY_MIN = 30
JOB_STUCK_MIN = 120       # a timer's job still running after this long
HEARTBEAT_MAX_MIN = 6
HELD_FLUSH_AFTER = (7, 15)
WATCHED_UNITS = ("ai-coach-v1.service", "ai-coach-telegram.service")
CHECK_FAILS_TOLD = 3       # a check that fails this many runs in a row (30 min) is told
DASHBOARD_HEALTH = "http://127.0.0.1:8000/healthz"


def _tz():
    from core.schedule import TZ
    return TZ


# --- state ---

def _load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state: dict):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, default=str)
    os.replace(tmp, STATE_PATH)


def recent_repairs(kind: str, now: datetime, days: int = REPEAT_DAYS) -> int:
    """How many times this kind of fix was made in the last `days` days."""
    cutoff = now - timedelta(days=days)
    n = 0
    try:
        with open(REPAIRS) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") == kind and datetime.fromisoformat(r["at"]) >= cutoff:
                    n += 1
    except OSError:
        pass
    return n


def _log_repair(kind: str, target: str, text: str, now: datetime):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(REPAIRS, "a") as f:
        f.write(json.dumps({"at": now.isoformat(timespec="seconds"), "kind": kind, "target": target,
                            "text": text}, ensure_ascii=False) + "\n")


class Run:
    """One pass: the fixes made and the problems found, and what to tell the athlete."""

    def __init__(self, now: datetime | None = None, dry_run: bool = False, state: dict | None = None):
        self.now = now or datetime.now(timezone.utc)
        self.dry_run = dry_run
        self.state = state if state is not None else _load_state()
        self.fixed: list[dict] = []
        self.problems: list[dict] = []
        self.checked: list[str] = []

    def repair(self, kind: str, target: str, text: str, fn, verify=None, tell: bool = True) -> bool:
        """Runs fix `fn` (unless the same kind of fix keeps coming back), then `verify` (True =
        fixed). Returns True when fixed."""
        if self.dry_run:
            self.fixed.append({"kind": kind, "target": target, "text": f"(dry run) would fix: {text}", "tell": False})
            return False
        n = recent_repairs(kind, self.now)
        if n >= REPEAT_LIMIT:
            self.problem(f"bug:{kind}", f"🐞 Not fixed again: {text} - the same fix was needed {n} times in "
                         f"{REPEAT_DAYS} days, so something keeps breaking it. Needs a fix in the code.",
                         once_per_days=REPEAT_DAYS)
            return False
        try:
            fn()
            ok = verify() if verify else True
        except Exception as e:
            logger.error(f"Fix {kind} for {target} failed", exc_info=True)
            self.problem(f"{kind}:{target}", f"⚠️ {text} - tried to fix it, failed: {e}")
            return False
        if not ok:
            self.problem(f"{kind}:{target}", f"⚠️ {text} - fixed, but it is still wrong after the fix.")
            return False
        _log_repair(kind, target, text, self.now)
        self.fixed.append({"kind": kind, "target": target, "text": text, "tell": tell})
        logger.info(f"Fixed ({kind}) {target}: {text}")
        return True

    def problem(self, key: str, text: str, once_per_days: float | None = None):
        self.problems.append({"key": key, "text": text, "once_per_days": once_per_days})
        logger.warning(f"Problem {key}: {text}")

    def message(self) -> str | None:
        """New things to tell: fixes marked tell, and problems not told yet (told once while they
        last). Updates the state's told list."""
        told = self.state.get("told", {})
        now_s = self.now.isoformat(timespec="seconds")
        keys = {p["key"] for p in self.problems}
        lines = [f"🔧 {f['text']}" for f in self.fixed if f["tell"]]
        for p in self.problems:
            last = told.get(p["key"])
            if last and p["once_per_days"] and datetime.fromisoformat(last) < self.now - timedelta(days=p["once_per_days"]):
                last = None
            if not last:
                lines.append(p["text"])
                told[p["key"]] = now_s
        # a problem gone is forgotten after a day (told again if it comes back later), a bug report after a week
        def keep(k: str, v: str) -> bool:
            days = REPEAT_DAYS if k.startswith("bug:") else 1
            return k in keys or datetime.fromisoformat(v) > self.now - timedelta(days=days)
        self.state["told"] = {k: v for k, v in told.items() if keep(k, v)}
        return "\n".join(lines) if lines else None

    def summary(self) -> dict:
        return {"at": self.now.isoformat(timespec="seconds"), "checked": self.checked,
                "fixed": self.fixed, "problems": [{"key": p["key"], "text": p["text"]} for p in self.problems]}


# --- 1. the Intervals.icu calendar ---

def _calendar(day: date) -> list[dict]:
    from core import workouts
    resp = workouts._api("GET", "/events", params={"oldest": day.isoformat(), "newest": day.isoformat(),
                                                   "category": "WORKOUT"})
    resp.raise_for_status()
    return [e for e in resp.json() if (e.get("external_id") or "").startswith(f"aicoach-{day.isoformat()}-")]


def _delete_event(event_id):
    """Through workouts.delete_planned_event: only the coach's own planned workouts, never one paired with
    an activity, never an activity."""
    from core import workouts
    workouts.delete_planned_event(event_id)


def _label(w: dict) -> str:
    return (w.get("name") or w.get("title") or w.get("kind") or "?").replace(" (AI coach)", "")


def _when(day: date, today: date) -> str:
    return {-1: "yesterday", 0: "today", 1: "tomorrow"}.get((day - today).days, day.isoformat())


def check_calendar(run: Run, today: date, fetch=_calendar):
    """Yesterday, today and tomorrow: what we think is on Intervals.icu against what is there."""
    from core import workouts
    for day in (today - timedelta(days=1), today, today + timedelta(days=1)):
        events = fetch(day)
        run.checked.append(f"calendar {day}")
        state = workouts._load(day)
        stored = state["workouts"]
        by_kind: dict[str, list[dict]] = {}
        for e in events:
            by_kind.setdefault(e["external_id"].removeprefix(f"aicoach-{day.isoformat()}-"), []).append(e)
        when = _when(day, today)

        for kind, evs in by_kind.items():   # the same workout there twice
            if len(evs) < 2:
                continue
            keep_id = (stored.get(kind) or {}).get("event_id")
            keep = (next((e for e in evs if e.get("paired_activity_id")), None)    # the done one stays
                    or next((e for e in evs if e["id"] == keep_id), None) or max(evs, key=lambda e: e["id"]))
            extra = [e for e in evs if e is not keep and not e.get("paired_activity_id")]
            if not extra:
                continue
            name = _label(keep)

            def fix(extra=extra, keep=keep, kind=kind, day=day):
                for e in extra:
                    _delete_event(e["id"])
                s = workouts._load(day)
                if kind in s["workouts"] and s["workouts"][kind].get("status") == "pushed":
                    s["workouts"][kind]["event_id"] = keep["id"]
                    workouts._save(s)
            if run.repair("calendar.duplicate", f"{day}/{kind}",
                          f"{name} ({when}) was on Intervals.icu {len(evs)} times - removed the extra "
                          f"{'copy' if len(extra) == 1 else 'copies'}.", fix):
                by_kind[kind] = [keep]

        for kind, w in stored.items():
            if w.get("status") != "pushed":
                continue
            evs = by_kind.get(kind, [])
            if any(e["id"] == w.get("event_id") for e in evs):
                continue
            if evs:   # re-created there under a new id: follow it
                new_id = evs[0]["id"]

                def relink(kind=kind, new_id=new_id, day=day):
                    s = workouts._load(day)
                    s["workouts"][kind]["event_id"] = new_id
                    workouts._save(s)
                run.repair("calendar.relink", f"{day}/{kind}", f"{_label(w)} ({when}) has a new id on Intervals.icu - "
                           "followed it.", relink, tell=False)
                continue

            def mark_skipped(kind=kind, day=day):
                s = workouts._load(day)
                s["workouts"][kind].update(status="skipped", event_id=None, pushed_at=None)
                workouts._save(s)
            run.repair("calendar.deleted", f"{day}/{kind}",
                       f"{_label(w)} ({when}) is no longer on Intervals.icu - deleted there? Marked as skipped here, "
                       "so nothing puts it back by itself. /workout pushes it again.", mark_skipped)

        _check_dropped(run, day, today, stored, by_kind)
        if day >= today:
            _check_failed_pushes(run, day, today, stored, by_kind)
            _check_steps(run, day, today, stored, by_kind)


def _done_sports(day: date) -> set[str]:
    from core.schedule import SPORT, _done
    return {SPORT[x["kind"]] for x in _done(day, day)}


def _check_dropped(run: Run, day: date, today: date, stored: dict, by_kind: dict):
    """A pushed workout the day's lock no longer has, not done: deleted on Intervals.icu. Only with a
    lock (the decision on record - not a plan that may just be rebuilding), and never one Intervals.icu
    paired with an activity."""
    from core import today as today_plan
    from core import workouts
    lock = today_plan.load(day)
    if not lock or lock.get("sessions") is None:
        return
    changed_at = (lock.get("history") or [{}])[-1].get("at") or lock.get("decided_at")
    if changed_at and run.now - datetime.fromisoformat(changed_at) < timedelta(minutes=PUSH_GRACE_MIN):
        return   # just changed: the bot removes it with its "plan changed" message (workouts.remove_dropped)
    locked = {s["kind"] for s in lock["sessions"]}
    candidates = [(k, w) for k, w in stored.items() if w.get("status") == "pushed" and k not in locked
                  and any(e["id"] == w.get("event_id") and not e.get("paired_activity_id") for e in by_kind.get(k, []))]
    if not candidates:
        return
    done = _done_sports(day)
    for kind, w in candidates:
        if w.get("sport") in done:
            continue

        def drop(kind=kind, event_id=w["event_id"], day=day):
            _delete_event(event_id)
            s = workouts._load(day)
            s["workouts"].pop(kind, None)
            workouts._save(s)
        if run.repair("calendar.dropped", f"{day}/{kind}",
                      f"{_label(w)} ({_when(day, today)}) was dropped from the plan but still on Intervals.icu - "
                      "removed there.", drop):
            by_kind.pop(kind, None)


def _check_failed_pushes(run: Run, day: date, today: date, stored: dict, by_kind: dict):
    """Today's queued workouts after the morning check, tomorrow's after the evening lock: pushed.
    Ours on the calendar that the plan no longer has: told."""
    from core import today as today_plan
    from core import workouts
    now_local = run.now.astimezone(_tz())
    wanted = set()
    if day < today:
        return
    if day == today:
        path = workouts._morning_file(today)
        if os.path.exists(path) and time.time() - os.path.getmtime(path) >= PUSH_GRACE_MIN * 60 \
                and any(w.get("status") == "queued" for w in stored.values()):
            wanted = {"queued"}
    else:
        at = ((today_plan.load(day) or {}).get("evening") or {}).get("at")
        if at and now_local - datetime.fromisoformat(at) >= timedelta(minutes=PUSH_GRACE_MIN):
            wanted = {"queued", "draft"}
    unknown = [k for k in by_kind if (stored.get(k) or {}).get("status") != "pushed"]
    if not wanted and not unknown:
        return   # nothing to look up in the plan (it takes a few seconds to build)
    plan_day = workouts.for_day(day)
    if plan_day["date"] != day.isoformat():
        return
    when = _when(day, today)
    for w in plan_day["workouts"]:
        if not w.get("in_plan") or w.get("done") or w["status"] not in wanted or by_kind.get(w["kind"]):
            continue

        def push(kind=w["kind"], d=day):
            workouts.push(d.isoformat(), kind, now=True)

        def pushed(kind=w["kind"], d=day):
            return workouts._load(d)["workouts"].get(kind, {}).get("status") == "pushed"
        run.repair("calendar.push", f"{day}/{w['kind']}",
                   f"{_label(w)} ({when}) should have been on Intervals.icu - the push had failed; pushed now.",
                   push, verify=pushed)
    planned = {x["kind"] for x in plan_day["workouts"] if x.get("in_plan")}
    for kind in unknown:   # ours on the calendar, but not pushed as far as we know
        if kind not in planned:
            run.problem(f"calendar.orphan:{day}/{kind}",
                        f"⚠️ {_label(by_kind[kind][0])} is on Intervals.icu for {when}, but the plan no longer has "
                        "it - delete it there if you won't do it.")


def _check_steps(run: Run, day: date, today: date, stored: dict, by_kind: dict):
    """Our workout on Intervals.icu (as it is there) whose steps don't match its name or the plan
    (workouts.main_set_problems), not done yet: built again from the plan and sent again. 2026-12-24:
    "Sweet spot 2x12" went out with one rep and was ridden from the watch."""
    from core import workouts
    done = None
    for kind, w in stored.items():
        if w.get("status") != "pushed":
            continue
        ev = next((e for e in by_kind.get(kind, []) if e["id"] == w.get("event_id")), None)
        if not ev or ev.get("paired_activity_id"):
            continue
        live = {**w, "name": ev.get("name") or w.get("name"), "description": ev.get("description") or w.get("description")}
        problems = workouts.main_set_problems(live)
        if not problems:
            continue
        done = _done_sports(day) if done is None else done
        if w.get("sport") in done:
            continue

        def push(kind=kind, d=day):
            workouts.push(d.isoformat(), kind, now=True)

        def matches(kind=kind, d=day):
            return not workouts.main_set_problems(workouts._load(d)["workouts"].get(kind, {}))
        run.repair("calendar.steps", f"{day}/{kind}",
                   f"{_label(w)} ({_when(day, today)}) on Intervals.icu didn't match the plan ({problems[0]}) - "
                   "built again and sent; sync the watch.", push, verify=matches)


# --- 2. after a new activity ---

def _intervals_activities(oldest: date, newest: date) -> list[dict]:
    import requests
    from core.db import load_env
    env = load_env()
    resp = requests.get(f"https://intervals.icu/api/v1/athlete/{env['INTERVALS_ATHLETE_ID']}/activities",
                        params={"oldest": oldest.isoformat(), "newest": newest.isoformat()},
                        auth=("API_KEY", env["INTERVALS_API_KEY"]), timeout=30)
    resp.raise_for_status()
    return [a for a in resp.json() if a.get("id") and not a.get("_note")]


def _run_sync(days: int = 2):
    import asyncio
    from core.chat import run_sync
    logger.info(asyncio.run(run_sync(days)))


def check_activities(run: Run, today: date, fetch=_intervals_activities, sync=_run_sync):
    """Every activity of the last 2 days on Intervals.icu is in the database (the 30-min sync)."""
    from core.overview import query
    acts = fetch(today - timedelta(days=2), today)
    run.checked.append("activities imported")
    ids = [a["id"] for a in acts]
    have = {r["external_id"] for r in query("SELECT external_id FROM activities WHERE external_id = ANY(%s);",
                                            (ids,))} if ids else set()
    seen = run.state.setdefault("missing_since", {})
    missing = [i for i in ids if i not in have]
    for i in list(seen):
        if i not in missing:
            seen.pop(i)
    for i in missing:
        seen.setdefault(i, run.now.isoformat(timespec="seconds"))
    late = [i for i in missing if run.now - datetime.fromisoformat(seen[i]) >= timedelta(minutes=MISSING_GRACE_MIN)]
    if not late:
        return

    def arrived():
        rows = query("SELECT external_id FROM activities WHERE external_id = ANY(%s);", (late,))
        return len(rows) == len(late)
    if run.repair("fresh.sync", ",".join(late), f"{len(late)} activit{'y' if len(late) == 1 else 'ies'} on "
                  "Intervals.icu hadn't reached the coach (the 30-min sync missed it) - synced now.",
                  lambda: sync(2), verify=arrived, tell=False):
        for i in late:
            seen.pop(i, None)


def _settled(created_at, now: datetime) -> bool:
    return created_at is not None and now - created_at >= timedelta(minutes=SETTLED_MIN)


def check_review(run: Run):
    """The latest workout has its Last workout review (written by the Strava-notes timer)."""
    from core import workout_review as wr
    w = wr.latest_workout()
    run.checked.append("last workout review")
    if not w or not wr.stale(w) or not _settled(w["created_at"], run.now) \
            or w["start_time"] < run.now - timedelta(days=wr.MAX_AGE_DAYS):
        return
    if w["review_at"] and not w["review"] and w["review_at"] > run.now - timedelta(minutes=wr.RETRY_MINUTES):
        return   # its own retry is pending
    run.repair("fresh.review", w["external_id"], f"{w['name']}: the Last workout review was missing - written now.",
               lambda: wr.review(w["external_id"]),
               verify=lambda: not wr.stale(wr.latest_workout() or {}), tell=False)


def check_bests(run: Run, sync=None):
    """Rides with power and runs of 5 km or more have their best efforts stored (core/bests.py)."""
    from core import bests
    from core.overview import query
    from core.plan import RIDE_TYPES, RUN_TYPES
    rows = query("""
        SELECT a.external_id, a.name, a.created_at FROM activities a
        WHERE a.superseded_by IS NULL AND a.start_time >= now() - interval '2 days'
          AND ((a.type = ANY(%s) AND a.avg_power_w > 0) OR (a.type = ANY(%s) AND a.distance_m >= 5000))
          AND NOT EXISTS (SELECT 1 FROM activity_bests b WHERE b.external_id = a.external_id);
    """, (list(RIDE_TYPES), list(RUN_TYPES)))
    run.checked.append("best efforts")
    done = run.state.setdefault("bests_tried", {})
    rows = [r for r in rows if _settled(r["created_at"], run.now) and r["external_id"] not in done]
    if not rows:
        return
    ids = [r["external_id"] for r in rows]

    def stored():
        have = {r["external_id"] for r in query("SELECT DISTINCT external_id FROM activity_bests WHERE external_id = ANY(%s);", (ids,))}
        for i in ids:   # tried once: an activity Intervals.icu has no curve for isn't tried every 10 min
            done[i] = run.now.isoformat(timespec="seconds")
        return have == set(ids)
    run.repair("fresh.bests", ",".join(ids), f"Best efforts of {', '.join(r['name'] for r in rows)} were missing - "
               "stored now.", sync or (lambda: bests.sync(3)), verify=stored, tell=False)
    cutoff = run.now - timedelta(days=3)
    run.state["bests_tried"] = {k: v for k, v in done.items() if datetime.fromisoformat(v) > cutoff}


def check_sessions(run: Run, sync=None):
    """Rides and runs of the last 2 days have their real intervals (core/session_analysis.py)."""
    from core import session_analysis
    run.checked.append("session intervals")
    done = run.state.setdefault("sessions_tried", {})
    # the sync every 30 min analyses a session from 20 min after its import: missing after 75 min = missed
    ids = [i for i in session_analysis.pending(2, run.now, settle_min=SESSIONS_SETTLED_MIN) if i not in done]
    if not ids:
        return

    def stored():
        from core.overview import query
        have = {r["external_id"] for r in query("SELECT external_id FROM activity_analysis WHERE external_id = ANY(%s);",
                                                (ids,))}
        for i in ids:   # tried once: a recording without streams isn't tried every 10 min
            done[i] = run.now.isoformat(timespec="seconds")
        return have == set(ids)
    run.repair("fresh.sessions", ",".join(ids), f"The intervals of {len(ids)} session(s) were missing - found now.",
               sync or (lambda: session_analysis.sync(2)), verify=stored, tell=False)
    cutoff = run.now - timedelta(days=3)
    run.state["sessions_tried"] = {k: v for k, v in done.items() if datetime.fromisoformat(v) > cutoff}


def check_next_session(run: Run):
    """The latest activity, when recent, has its next session decided."""
    from core import next_session as ns
    from core.overview import query
    a = ns.latest_activity()
    run.checked.append("next session")
    if not a or not ns.is_current(a) or ns._stored(a["external_id"]):
        return
    created = query("SELECT created_at FROM activities WHERE external_id = %s;", (a["external_id"],))
    if not created or not _settled(created[0]["created_at"], run.now):
        return
    run.repair("fresh.next_session", a["external_id"], f"After {a['name']}: the next session wasn't decided - "
               "decided now.", lambda: ns.get_or_decide(a), verify=lambda: bool(ns._stored(a["external_id"])),
               tell=False)


def check_strava_notes(run: Run):
    """No activity waits for its Strava note for hours (the timer posts every 10 min)."""
    from core import strava_notes
    from core.overview import query
    late = query("""
        SELECT external_id, name FROM activities
        WHERE superseded_by IS NULL AND strava_note_at IS NULL AND moving_time_sec >= %s
          AND start_time >= now() - %s * interval '1 day' AND created_at <= now() - %s * interval '1 minute'
    """, (strava_notes.MIN_MINUTES * 60, strava_notes.MAX_AGE_DAYS, NOTE_LATE_MIN))
    run.checked.append("strava notes")
    if not late:
        return
    ids = [r["external_id"] for r in late]

    def posted():
        return not query("SELECT 1 FROM activities WHERE external_id = ANY(%s) AND strava_note_at IS NULL;", (ids,))
    tried = run.state.setdefault("notes_tried", {})
    new = [i for i in ids if i not in tried]
    if new:
        for i in new:
            tried[i] = run.now.isoformat(timespec="seconds")
        if run.repair("fresh.strava_note", ",".join(new), f"The Strava note for {', '.join(r['name'] for r in late)} "
                      "was hours late - posted now.", strava_notes.post_pending, verify=posted, tell=False):
            return
    for r in late:
        if r["external_id"] not in new:
            run.problem(f"fresh.strava_note:{r['external_id']}", f"⚠️ No Strava note yet for {r['name']} - is it on "
                        "Strava? (/strava writes one by hand)")
    run.state["notes_tried"] = {k: v for k, v in tried.items() if k in ids}


# --- 3. stuck work ---

def check_database(run: Run, conn_factory=None):
    """Our sessions stuck in a transaction (they hold locks) end; runaway queries are cancelled."""
    from core.db import get_connection
    conn = (conn_factory or get_connection)()
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("""
                SELECT pid, state, left(query, 80), extract(epoch FROM now() - state_change) / 60 AS minutes
                FROM pg_stat_activity
                WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()
                  AND ((state = 'idle in transaction' AND state_change < now() - %s * interval '1 minute')
                    OR (state = 'active' AND query_start < now() - %s * interval '1 minute'));
            """, (IDLE_TX_MIN, LONG_QUERY_MIN))
            rows = cur.fetchall()
            run.checked.append("database sessions")
            for pid, state, q, minutes in rows:
                idle = state != "active"
                fn = "pg_terminate_backend" if idle else "pg_cancel_backend"

                def end(pid=pid, fn=fn):
                    cur.execute(f"SELECT {fn}(%s);", (pid,))
                run.repair("stuck.db_idle" if idle else "stuck.db_query", str(pid),
                           f"A database session {'idle inside a transaction' if idle else 'running one query'} for "
                           f"{minutes:.0f} min ({q!r}) - {'ended' if idle else 'cancelled'}.", end, tell=False)
    finally:
        conn.close()


def _systemctl_show(unit: str, props: str) -> dict:
    r = subprocess.run(["systemctl", "show", unit, "-p", props], capture_output=True, text=True, timeout=10)
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def _timers() -> list[str]:
    deploy = os.path.join(ROOT, "deploy")
    return sorted(n for n in os.listdir(deploy) if n.endswith(".timer"))


def _ts(value: str) -> datetime | None:
    """systemd's timestamp ("Sat 2026-12-19 09:40:51 UTC") as a UTC datetime."""
    try:
        parts = value.split()
        return datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) \
            if parts[-1] == "UTC" else None
    except (IndexError, ValueError):
        return None


def check_units(run: Run, show=_systemctl_show, timers=_timers):
    """Every timer is active; no timer's job has been running for hours (it would block the next run)."""
    run.checked.append("timers")
    for timer in timers():
        t = show(timer, "ActiveState")
        if t.get("ActiveState") != "active":
            run.problem(f"stuck.timer:{timer}", f"⚠️ {timer} isn't active ({t.get('ActiveState')}): its job no "
                        "longer runs. `systemctl enable --now` it.")
        service = timer.removesuffix(".timer") + ".service"
        s = show(service, "ActiveState,ActiveEnterTimestamp,ExecMainStartTimestamp")
        started = _ts(s.get("ExecMainStartTimestamp", ""))
        if s.get("ActiveState") == "activating" and started and run.now - started > timedelta(minutes=JOB_STUCK_MIN):
            run.problem(f"stuck.job:{service}", f"⚠️ {service} has been running since {started:%H:%M} UTC - stuck? "
                        "Its timer can't start it again until it ends.")


def check_held_notifications(run: Run):
    """Notifications held overnight go out after 07:00 (the bot flushes them every 10 min)."""
    from core import notify
    from core.db import load_env
    run.checked.append("held notifications")
    local = run.now.astimezone(_tz())
    if notify.quiet(local) or (local.hour, local.minute) < HELD_FLUSH_AFTER:
        return
    if not os.path.exists(notify.HELD) or os.path.getsize(notify.HELD) == 0:
        return
    run.repair("stuck.held", "notify_held", "Notifications held overnight were still unsent - sent now.",
               lambda: notify.flush_held(load_env()), verify=lambda: not os.path.exists(notify.HELD), tell=False)


# --- 4. hangs ---

def beat():
    """The Telegram bot's heartbeat (a job in its event loop, every minute)."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(HEARTBEAT, "w") as f:
        f.write(datetime.now(timezone.utc).isoformat(timespec="seconds"))


def _dashboard_ok() -> tuple[bool, str]:
    import requests
    try:
        r = requests.get(DASHBOARD_HEALTH, timeout=15)
        return r.ok, f"HTTP {r.status_code}"
    except requests.RequestException as e:
        return False, type(e).__name__


def check_liveness(run: Run, probe=_dashboard_ok, show=_systemctl_show):
    """The dashboard answers, the bot's heartbeat is fresh; a watchdog restart is told once."""
    run.checked.append("liveness")
    ok, why = probe()
    fails = run.state.get("dashboard_fails", 0)
    run.state["dashboard_fails"] = 0 if ok else fails + 1
    if not ok and fails + 1 >= 2:   # two runs in a row (20 min): not a restart in progress
        run.problem("hang.dashboard", f"⚠️ The dashboard doesn't answer ({why}) - the 30-min data sync goes "
                    "through it too. The systemd watchdog restarts it if its loop is stuck; if this stays, "
                    "check `journalctl -u ai-coach-v1`.")
    try:
        with open(HEARTBEAT) as f:
            last = datetime.fromisoformat(f.read().strip())
    except (OSError, ValueError):
        last = None
    if last and run.now - last > timedelta(minutes=HEARTBEAT_MAX_MIN):
        run.problem("hang.telegram", f"⚠️ The Telegram bot's heartbeat stopped at {last.astimezone(_tz()):%H:%M} - "
                    "it may be stuck. The systemd watchdog should restart it.")
    seen = run.state.setdefault("restarts", {})
    for unit in WATCHED_UNITS:
        s = show(unit, "NRestarts,Result,InvocationID")
        n, inv = int(s.get("NRestarts") or 0), s.get("InvocationID")
        prev = seen.get(unit) or {}
        if prev and n > prev.get("n", 0):
            name = "dashboard" if unit == "ai-coach-v1.service" else "Telegram bot"
            run.fixed.append({"kind": "hang.restarted", "target": unit, "tell": True,
                              "text": f"The {name} stopped responding or crashed and was restarted by systemd "
                                      f"({n - prev['n']}x since the last check)."})
            _log_repair("hang.restarted", unit, f"restarted by systemd ({s.get('Result')})", run.now)
        seen[unit] = {"n": n, "invocation": inv}


# --- the run ---

CHECKS = ("calendar", "activities", "review", "bests", "sessions", "next_session", "strava_notes", "database",
          "units", "held", "liveness")


def run(now: datetime | None = None, dry_run: bool = False, only: tuple[str, ...] = CHECKS) -> Run:
    r = Run(now, dry_run)
    today = r.now.astimezone(_tz()).date()
    steps = {
        "calendar": lambda: check_calendar(r, today),
        "activities": lambda: check_activities(r, today),
        "review": lambda: check_review(r),
        "bests": lambda: check_bests(r),
        "sessions": lambda: check_sessions(r),
        "next_session": lambda: check_next_session(r),
        "strava_notes": lambda: check_strava_notes(r),
        "database": lambda: check_database(r),
        "units": lambda: check_units(r),
        "held": lambda: check_held_notifications(r),
        "liveness": lambda: check_liveness(r),
    }
    fails = r.state.setdefault("check_fails", {})
    for name in only:
        try:
            steps[name]()
            fails.pop(name, None)
        except Exception as e:   # one check failing (an API down) doesn't stop the others
            logger.warning(f"Heal check {name} failed: {e}", exc_info=True)
            fails[name] = fails.get(name, 0) + 1
            if fails[name] >= CHECK_FAILS_TOLD:   # an API blip passes by itself; told when it lasts
                r.problem(f"check:{name}", f"⚠️ The self-heal check '{name}' keeps failing: {e}")
    return r


def finish(r: Run, notify: bool = True) -> str | None:
    """Tells the athlete what's new (through the night hold) and saves the state."""
    text = r.message()
    if text and notify and not r.dry_run:
        from core.db import load_env
        from core.notify import notify_telegram
        notify_telegram(load_env(), text, source="heal")
    r.state["last"] = r.summary()
    if not r.dry_run:
        _save_state(r.state)
    return text
