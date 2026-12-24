"""
Self-check: does every place show the same, sane plan? (2026-12-08: the athlete reported a bug
almost every second day - two sessions on one day overwritten, a 70 and a 60 min run both on the
dashboard, five versions of one morning, an FTP test planned as a gym day. Each was a place that
disagreed with another, or a rule the plan broke, found by the athlete. This finds them first.)

`run()` builds what the athlete sees - the 7-day plan, today's locked plan, the next session,
the workouts, /week and the last 7 days - and checks invariants that must always hold:

- the plan builds, twice the same (no hidden state);
- today's locked sessions are the plan's today, word for word; the stored next session is the
  plan's next session (the dashboard and the briefing show the stored one);
- every pinned session is on its day, with its kinds (the athlete applied it);
- no session on a no-training day, at most one endurance session a day, no hard days back to
  back (unless the athlete pinned one), no test dropped, no empty or broken text;
- every session builds a workout; a workout already on Intervals.icu that the plan has since
  changed is a notice (the morning message asks to tap Update);
- tomorrow as the morning check would lay it out (green, from what is known tonight) passes the
  same rules.

It is read-only: nothing is saved, no model is asked, nothing is sent (scripts/self_check.py
alerts and records). `problems` are bugs; `notices` are worth knowing but expected.
The same checks run on recorded real days in the tests (tests/test_golden_days.py).
"""
import logging
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("AI_COACH_V1.selfcheck")

NEXT_SESSION_GRACE_MIN = 45   # the sync re-decides a stale next session every 30 min
# "Title: Title:" - a session title repeated in front of its own detail (2026-12-18).
REPEATED_TITLE = re.compile(r"(?<![\w-])([A-Z][\w ()+/-]{2,40}?): \1:")
BROKEN_TEXT = re.compile(r"\bNone\b|\bnan\b|\{|\}|\[\]|\(\)")   # a value that didn't fill in


@contextmanager
def read_only():
    """No writes from the plan (today's kept plan), no model calls for pinned workouts."""
    from core import schedule, workouts
    saved = schedule._save_today_plan, workouts.pinned_steps

    def cached_steps(text: str, sport: str) -> dict | None:
        import hashlib
        targets, _ = workouts._target_text(sport)
        key = hashlib.sha256(f"{sport}|{text}|{targets}".encode()).hexdigest()[:16]
        hit = workouts._pin_cache().get(key)
        return hit if hit and hit.get("workout") else None

    from core import training_weather
    saved_move = training_weather.save_move
    schedule._save_today_plan = lambda *a, **k: None
    workouts.pinned_steps = cached_steps
    training_weather.save_move = lambda *a, **k: None
    try:
        yield
    finally:
        schedule._save_today_plan, workouts.pinned_steps = saved
        training_weather.save_move = saved_move


class _Report:
    def __init__(self):
        self.problems, self.notices, self.checked = [], [], []

    def bug(self, check: str, text: str, day: str | None = None):
        self.problems.append({"check": check, "day": day, "text": text})

    def note(self, check: str, text: str, day: str | None = None):
        self.notices.append({"check": check, "day": day, "text": text})

    def guard(self, check: str, fn, *args):
        """Runs one check; a crash in it is a problem of its own."""
        self.checked.append(check)
        try:
            return fn(*args)
        except Exception as e:
            logger.warning(f"Self-check {check} crashed", exc_info=True)
            self.bug(check, f"crashed: {type(e).__name__}: {e}")
            return None


def _strip(plan: dict) -> dict:
    return {k: v for k, v in plan.items() if k != "generated"}


def _kinds(day: dict) -> list[str]:
    return [s["kind"] for s in day["sessions"]]


def check_days(r: _Report, plan: dict, label: str, today: date, done: list[dict] | None = None):
    """The rules every laid-out week must keep."""
    from core import availability
    from core.schedule import ENDURANCE, HARD, SPORT, TESTS, TITLES, kinds_left, pin_parts
    avail = availability.load()
    test_titles = {TITLES[k] for k in TESTS}
    # A test readiness held (core/schedule: amber first day) is a decision, not a loss (2026-12-22).
    held = {w["monday"] for w in plan.get("weeks", []) if (w.get("test") or {}).get("held", "").startswith("readiness")}
    for x in plan["dropped"]:
        if x["session"] in test_titles and x["week"] not in held:
            r.bug("test dropped", f"{label}: the {x['session']} of the week of {x['week']} was dropped")
    prev_hard_pinned = None    # (date, hard kinds pinned?) of the day before, when it had a hard session
    done = done or []
    for i, day in enumerate(plan["days"]):
        d = date.fromisoformat(day["date"])
        ks = _kinds(day)
        for s in day["sessions"]:
            if s["kind"] not in SPORT:
                r.bug("unknown kind", f"{label}: {s['kind']!r}", day["date"])
            for field in ("title", "detail"):
                text = str(s.get(field) or "")
                if not text.strip() or BROKEN_TEXT.search(text):
                    r.bug("broken text", f"{label}: {s['kind']} {field} = {text[:80]!r}", day["date"])
        if day["status"] in availability.NO_TRAINING and ks:
            r.bug("training on a day off", f"{label}: {day['status']} day has {ks}", day["date"])
        if sum(k in ENDURANCE for k in ks) > 1:
            r.bug("two endurance sessions", f"{label}: {ks}", day["date"])
        pin = availability.planned_session(d, avail)
        if pin and day["status"] not in availability.NO_TRAINING:
            # A later "no gym today" overrides that part of the pin (2026-12-22: heavy legs skipped).
            no = availability.without(d, avail)
            want = [k for k in pin_parts(pin) if SPORT.get(k) not in no]
            if d == today:
                want = kinds_left(d, want)
            missing = [k for k in want if k not in ks]
            if missing:
                r.bug("pin not honoured", f"{label}: pinned {', '.join(TITLES[k] for k in missing)} "
                      f"({pin['session'][:60]!r}) missing; the day has {ks or 'nothing'}", day["date"])
        hard = [s for s in day["sessions"] if s["kind"] in HARD and SPORT[s["kind"]] != "gym"]
        if hard:
            pinned = any(s.get("pinned") for s in hard)
            yday = d - timedelta(days=1)
            if prev_hard_pinned and prev_hard_pinned[0] == yday and not (pinned or prev_hard_pinned[1]):
                r.bug("hard days back to back", f"{label}: {yday} and {d} are both hard", day["date"])
            if i == 0 and not pinned and not plan.get("locked") and any(
                    x["day"] == yday and x["kind"] in HARD and SPORT[x["kind"]] != "gym" for x in done):
                r.bug("hard days back to back", f"{label}: hard on {d}, the day after a hard session done", day["date"])
            prev_hard_pinned = (d, pinned)
        else:
            prev_hard_pinned = None


# Independent of how the plan reads a pin (core/schedule.pin_parts): plain cues in the athlete's
# own words. 2026-12-08: "Ride - FTP ramp test ... add-on: light full-body strength" was read as a
# heavy-legs gym day - the words name a test and a ride, the reading had neither.
CUE_TEST = re.compile(r"\btest\b", re.IGNORECASE)
CUE_NO_TEST = re.compile(r"\bno\b[^.;]{0,25}\btest\b|\btest\b[^.;]{0,30}\b(?:on|is on|moves? to)\s+"
                         r"(?:mon|tue|wed|thu|fri|sat|sun)", re.IGNORECASE)
CUE_SPORT = {"ride": re.compile(r"\b(?:ride|bike|cycling|ftp|watts?|\d+ ?W)\b", re.IGNORECASE),
             "run": re.compile(r"\b(?:run|jog|pace|/km)\b", re.IGNORECASE)}


def check_pin_reading(r: _Report, plan: dict):
    """Each pinned day of the window: the kinds the plan reads against what the words say."""
    from core import availability
    from core.schedule import SPORT, TESTS, pin_parts
    avail = availability.load()
    for day in plan["days"]:
        pin = availability.planned_session(date.fromisoformat(day["date"]), avail)
        if not pin:
            continue
        kinds = list(pin_parts(pin))
        text = pin["session"]
        lead = text.split(" + ")[0][:80]   # the main session's words
        if CUE_TEST.search(lead) and not CUE_NO_TEST.search(text) and not any(k in TESTS for k in kinds):
            r.bug("pin misread", f"{text[:70]!r} names a test; the plan reads {kinds}", day["date"])
        for sport, cue in CUE_SPORT.items():
            other = CUE_SPORT["run" if sport == "ride" else "ride"]
            if cue.search(lead) and not other.search(lead) and not any(SPORT[k] == sport for k in kinds):
                r.bug("pin misread", f"{text[:70]!r} is a {sport}; the plan reads {kinds}", day["date"])


def check_availability(r: _Report, today: date):
    """Nothing still current sits in the history (where the plan no longer sees a pinned session)."""
    from core import availability
    with availability._locked():
        data = availability._read_raw()
    for e in data["history"]:
        if e.get("dates") and max(e["dates"]) >= today.isoformat():
            r.bug("availability archived early", f"{e['kind']} {e['dates'][0]}..{e['dates'][-1]} "
                  f"({(e.get('session') or e.get('note') or '')[:50]!r}) is in the history, still current", e["dates"][-1])


def check_lock(r: _Report, plan: dict, today: date):
    """Today's locked sessions (minus what's done) = the plan's today, word for word."""
    from core import today as today_plan
    from core.schedule import kinds_left
    lock = today_plan.load(today)
    if not lock:
        return
    left = kinds_left(today, [s["kind"] for s in lock["sessions"]])
    want = [(s["kind"], s["detail"]) for s in lock["sessions"] if s["kind"] in left]
    day = next((x for x in plan["days"] if x["date"] == today.isoformat()), None)
    have = [(s["kind"], s["detail"]) for s in day["sessions"]] if day else []
    if sorted(want) != sorted(have):
        r.bug("today differs from the lock", f"locked v{lock['version']}: {want or 'nothing left'}; the plan shows: "
              f"{have or 'nothing'}", today.isoformat())


def check_tomorrow_lock(r: _Report, plan: dict, today: date):
    """Tomorrow, locked and sent to Intervals.icu the evening before (core/evening.py) = the plan's
    tomorrow, word for word - unless its availability changed since (the morning lays it out again)."""
    from core import today as today_plan
    d = today + timedelta(days=1)
    lock = today_plan.load(d)
    if not lock or today_plan._availability_key(d) != lock.get("availability"):
        return
    want = [(s["kind"], s["detail"]) for s in lock["sessions"]]
    day = next((x for x in plan["days"] if x["date"] == d.isoformat()), None)
    have = [(s["kind"], s["detail"]) for s in day["sessions"]] if day else []
    if sorted(want) != sorted(have):
        r.bug("tomorrow differs from the evening lock", f"sent last evening: {want or 'rest'}; the plan shows: "
              f"{have or 'nothing'}", d.isoformat())


EVENING_CHANGES_PER_WEEK = 2


def check_evening_changes(r: _Report, today: date):
    """How often the morning changed what was sent the evening before (last 7 days). More than
    EVENING_CHANGES_PER_WEEK: the rules are too loose, or the evening data too thin."""
    from core import today as today_plan
    changed = []
    for i in range(7):
        lock = today_plan.load(today - timedelta(days=i))
        if lock and lock.get("evening") and lock["version"] > 1:
            changed.append(f"{lock['date']}: {lock['history'][1]['reason']}")
    if len(changed) > EVENING_CHANGES_PER_WEEK:
        r.note("evening plan changed often", f"{len(changed)} mornings in 7 days changed the evening's session: "
               + "; ".join(changed))


def check_next_session(r: _Report, now: datetime):
    """The stored next session (dashboard card, briefing, coach) = the plan's next session."""
    from core.next_session import code_session, latest_activity, session_line, MAX_AGE_HOURS
    a = latest_activity()
    if not a or not a.get("next_session") or not a.get("next_session_at"):
        return
    age = now - a["next_session_at"]
    if age > timedelta(hours=MAX_AGE_HOURS):
        return   # stale: the next sync re-decides it
    stored, plan = session_line(a["next_session"]), code_session()["line"]
    # Stored before 2026-12-18 with the title twice ("Easy run: Easy run: ..."): the same session.
    same = REPEATED_TITLE.sub(lambda m: f"{m.group(1)}:", stored) == plan
    if not same and age > timedelta(minutes=NEXT_SESSION_GRACE_MIN):
        r.bug("next session differs from the plan", f"stored {a['next_session_at']:%d.%m. %H:%M} UTC: {stored[:120]!r}; "
              f"the plan: {plan[:120]!r}")


def check_workouts(r: _Report, plan: dict, today: date):
    """Every session builds a workout; pushed workouts against the plan."""
    from core import workouts
    from core.schedule import _done, SPORT
    for day in plan["days"][:2]:
        d = date.fromisoformat(day["date"])
        monday = (d - timedelta(days=d.weekday())).isoformat()
        week = next((w for w in plan["weeks"] if w["monday"] == monday), {})
        built = {}
        for s in day["sessions"]:
            w = workouts.build_workout(s, day, week)
            if s["sport"] != "gym" and not s["pinned"] and not w.get("moving_time_sec"):
                r.bug("workout without duration", f"{s['title']}: {s['detail'][:80]!r}", day["date"])
            built[s["kind"]] = w
            for p in workouts.main_set_problems(w):
                r.bug("workout = plan", f"{s['title']}: {p}", day["date"])
        stored = workouts._load(d)["workouts"]
        done_sports = {SPORT[x["kind"]] for x in _done(d, d)} if d <= today else set()
        # What went to Intervals.icu (or waits to), done or not: 2026-12-24 "Sweet spot 2x12" went out
        # as 1x12 and was ridden from the watch.
        for k, prev in stored.items():
            if prev.get("status") in ("pushed", "queued"):
                for p in workouts.main_set_problems(prev):
                    r.bug("workout = plan", f"{prev.get('title')} on Intervals.icu: {p}", day["date"])
        for k, prev in stored.items():
            if prev.get("status") != "pushed":
                continue
            if k not in built:
                if prev.get("sport") not in done_sports:
                    r.note("pushed workout not in the plan", f"{prev.get('title')} is on Intervals.icu but no longer "
                           "planned - remove it there", day["date"])
            elif prev.get("plan_detail") != built[k]["plan_detail"]:
                r.note("pushed workout outdated", f"{prev.get('title')} on Intervals.icu is an older version - tap "
                       "Update", day["date"])


def repeated_title(text: str) -> str | None:
    """A session title said twice in a row ("Gym - heavy legs: Gym - heavy legs: Squat ..."), or None."""
    m = REPEATED_TITLE.search(text or "")
    return m.group(0) if m else None


def check_surfaces(r: _Report, plan: dict, today: date):
    """The texts the athlete reads render: /week, the plan summary, today's line, the next session,
    the last 7 days - and no session title is said twice in a row."""
    from core import last_week, schedule
    from core import today as today_plan
    from core.next_session import code_session
    texts = [("/week", schedule.markdown(plan)), ("plan summary", schedule.summary(plan)),
             ("next session", (code_session() or {}).get("line") or "-")]
    for name, text in texts[:2]:
        if not text or BROKEN_TEXT.search(text):
            r.bug("broken text", f"{name} renders {text[:80]!r}")
    if lock := today_plan.load(today):
        texts.append(("today's plan", today_plan.summary(lock["sessions"])))
    for name, text in texts:
        if rep := repeated_title(text):
            r.bug("title said twice", f"{name} reads {rep!r}")
    lw = last_week.build(today)
    if not isinstance(lw, dict) or "days" not in lw:
        r.bug("last 7 days", f"unexpected result {str(lw)[:80]}")


def run(now: datetime | None = None) -> dict:
    """All checks, read-only. {at, problems, notices, checked}."""
    from core import schedule
    from core.overview import clear_cache
    clear_cache()
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(schedule.TZ).date()
    r = _Report()
    with read_only():
        plan = r.guard("plan builds", schedule.build)
        if plan:
            again = r.guard("plan is deterministic", schedule.build)
            if again and _strip(again) != _strip(plan):
                r.bug("plan is deterministic", "two builds in a row differ")
            monday = today - timedelta(days=today.weekday())
            done = r.guard("done sessions", schedule._done, monday - timedelta(days=1), today) or []
            r.guard("week rules", check_days, r, plan, "plan", today, done)
            r.guard("pins read right", check_pin_reading, r, plan)
            r.guard("availability intact", check_availability, r, today)
            r.guard("today = lock", check_lock, r, plan, today)
            r.guard("tomorrow = evening lock", check_tomorrow_lock, r, plan, today)
            r.guard("evening plan changes", check_evening_changes, r, today)
            r.guard("next session = plan", check_next_session, r, now)
            r.guard("workouts", check_workouts, r, plan, today)
            r.guard("what the athlete reads", check_surfaces, r, plan, today)
        tomorrow = today + timedelta(days=1)
        # Green, but with tonight's running limit: it comes from the last weeks' run volume and is still
        # there in the morning (2026-12-21: without it the preview placed the held CS test, found no room
        # and reported it as dropped).
        limit = (plan or {}).get("running_limit") or "none"
        morning = {"level": "green", **({"running": {"limit": limit}} if limit != "none" else {})}
        preview = r.guard("tomorrow builds", schedule.build, tomorrow, morning, False)
        if preview:
            r.guard("tomorrow's rules", check_days, r, preview, "tomorrow", tomorrow, [])
            r.guard("availability intact after tomorrow", check_availability, r, today)
            if preview["days"] and preview["days"][0]["date"] != tomorrow.isoformat():
                from core import availability
                st = availability.day_status(tomorrow)
                if not (st and st["kind"] in availability.NO_TRAINING):
                    r.bug("tomorrow missing", f"tomorrow's plan starts on {preview['days'][0]['date']}")
    return {"at": now.isoformat(timespec="minutes"), "today": today.isoformat(),
            "problems": r.problems, "notices": r.notices, "checked": r.checked}


def text(result: dict) -> str:
    """For Telegram."""
    lines = []
    if result["problems"]:
        lines.append(f"🔧 Self-check found {len(result['problems'])} problem(s) - I'll look at them:")
        lines += [f"- {p['check']}{' (' + p['day'] + ')' if p.get('day') else ''}: {p['text']}"
                  for p in result["problems"]]
    if result["notices"]:
        lines.append("ℹ️ " + "; ".join(f"{n['text']}" + (f" ({n['day']})" if n.get("day") else "")
                                      for n in result["notices"]))
    return "\n".join(lines) or "✅ Self-check: everything agrees."
