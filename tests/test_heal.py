"""Self-heal (core/heal.py): what it fixes, what it only tells, and the rule that a fix which keeps
coming back is reported as a bug instead. No database, API or systemd: everything is patched in."""
import json
import os
import socket
from datetime import date, datetime, timedelta, timezone

import pytest

from core import heal, watchdog, workouts

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 19)


@pytest.fixture(autouse=True)
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(heal, "STATE_DIR", str(tmp_path / "heal"))
    monkeypatch.setattr(heal, "STATE_PATH", str(tmp_path / "heal" / "state.json"))
    monkeypatch.setattr(heal, "REPAIRS", str(tmp_path / "heal" / "repairs.jsonl"))
    monkeypatch.setattr(heal, "HEARTBEAT", str(tmp_path / "heal" / "telegram"))
    monkeypatch.setattr(workouts, "STATE_DIR", str(tmp_path / "workouts"))
    from core import today as today_plan
    monkeypatch.setattr(today_plan, "load", lambda d=None: None)


def run() -> heal.Run:
    return heal.Run(NOW, state={})


# --- the rules ---

def test_a_fix_is_logged_and_told_once():
    r = run()
    calls = []
    assert r.repair("x.fix", "a", "Fixed a.", lambda: calls.append(1))
    assert calls == [1] and heal.recent_repairs("x.fix", NOW) == 1
    assert r.message() == "🔧 Fixed a."


def test_a_fix_that_keeps_coming_back_is_a_bug_not_a_third_fix():
    for _ in range(heal.REPEAT_LIMIT):
        assert run().repair("x.fix", "a", "Fixed a.", lambda: None)
    r = run()
    calls = []
    assert not r.repair("x.fix", "a", "Fixed a.", lambda: calls.append(1))
    assert calls == [], "not fixed a third time"
    assert r.problems[0]["key"] == "bug:x.fix" and "Needs a fix in the code" in r.problems[0]["text"]
    msg = r.message()
    assert msg.startswith("🐞")
    r2 = heal.Run(NOW + timedelta(minutes=10), state=r.state)
    r2.repair("x.fix", "a", "Fixed a.", lambda: None)
    assert r2.message() is None, "the bug is told once a week, not every 10 min"


def test_a_fix_that_did_not_take_is_reported():
    r = run()
    assert not r.repair("x.fix", "a", "Broken a.", lambda: None, verify=lambda: False)
    assert "still wrong after the fix" in r.problems[0]["text"]
    assert heal.recent_repairs("x.fix", NOW) == 0


def test_problems_are_told_once_while_they_last_and_not_again_the_same_day():
    r = run()
    r.problem("p", "⚠️ P")
    assert r.message() == "⚠️ P"
    r = heal.Run(NOW + timedelta(minutes=10), state=r.state)
    r.problem("p", "⚠️ P")
    assert r.message() is None
    r = heal.Run(NOW + timedelta(minutes=20), state=r.state)           # gone
    assert r.message() is None
    r = heal.Run(NOW + timedelta(hours=2), state=r.state)
    r.problem("p", "⚠️ P")                                                  # back the same day: not again
    assert r.message() is None
    r = heal.Run(NOW + timedelta(days=2), state=r.state)
    assert r.message() is None
    r = heal.Run(NOW + timedelta(days=2, minutes=10), state=r.state)
    r.problem("p", "⚠️ P")
    assert r.message() == "⚠️ P"


def test_dry_run_fixes_nothing():
    r = heal.Run(NOW, dry_run=True, state={})
    calls = []
    assert not r.repair("x.fix", "a", "Fixed a.", lambda: calls.append(1))
    assert calls == [] and r.message() is None and "would fix" in r.fixed[0]["text"]


def test_a_check_that_fails_is_told_only_when_it_keeps_failing(monkeypatch):
    monkeypatch.setattr(heal, "check_units", lambda r: (_ for _ in ()).throw(RuntimeError("API down")))
    msgs = []
    for i in range(heal.CHECK_FAILS_TOLD):
        r = heal.run(NOW + timedelta(minutes=10 * i), only=("units",))
        msgs.append(r.message())
        heal._save_state(r.state)
    assert msgs[:-1] == [None] * (heal.CHECK_FAILS_TOLD - 1)
    assert "keeps failing" in msgs[-1]


# --- 1. the calendar ---

def stored(day: date, **kinds):
    workouts._save({"date": day.isoformat(), "workouts": kinds})


def ev(day: date, kind: str, eid: int, name: str = "Long ride (AI coach)") -> dict:
    return {"id": eid, "external_id": f"aicoach-{day.isoformat()}-{kind}", "name": name}


def test_calendar_duplicate_removed_and_the_pushed_one_kept(monkeypatch):
    stored(TODAY, long_ride={"status": "pushed", "event_id": 2, "name": "Long ride (AI coach)"})
    deleted = []
    monkeypatch.setattr(heal, "_delete_event", deleted.append)
    cal = {TODAY: [ev(TODAY, "long_ride", 1), ev(TODAY, "long_ride", 2), ev(TODAY, "long_ride", 3)]}
    r = run()
    heal.check_calendar(r, TODAY, fetch=lambda d: cal.get(d, []))
    assert sorted(deleted) == [1, 3]
    assert workouts._load(TODAY)["workouts"]["long_ride"]["event_id"] == 2
    assert "3 times" in r.message()


def test_calendar_workout_deleted_there_is_marked_skipped_not_pushed_again(monkeypatch):
    stored(TODAY + timedelta(days=1), easy_run={"status": "pushed", "event_id": 7, "name": "Easy run (AI coach)"})
    r = run()
    heal.check_calendar(r, TODAY, fetch=lambda d: [])
    w = workouts._load(TODAY + timedelta(days=1))["workouts"]["easy_run"]
    assert w["status"] == "skipped" and w["event_id"] is None
    assert "Easy run (tomorrow) is no longer on Intervals.icu" in r.message()


def test_calendar_recreated_event_is_followed_quietly(monkeypatch):
    stored(TODAY, long_ride={"status": "pushed", "event_id": 2, "name": "Long ride (AI coach)"})
    r = run()
    heal.check_calendar(r, TODAY, fetch=lambda d: [ev(TODAY, "long_ride", 9)] if d == TODAY else [])
    assert workouts._load(TODAY)["workouts"]["long_ride"]["event_id"] == 9
    assert r.message() is None


def test_calendar_in_step_does_nothing(monkeypatch):
    stored(TODAY, long_ride={"status": "pushed", "event_id": 2})
    r = run()
    heal.check_calendar(r, TODAY, fetch=lambda d: [ev(TODAY, "long_ride", 2)] if d == TODAY else [])
    assert not r.fixed and not r.problems


def test_failed_push_after_the_evening_lock_is_redone(monkeypatch):
    tomorrow = TODAY + timedelta(days=1)
    from core import today as today_plan
    monkeypatch.setattr(today_plan, "load", lambda d=None: {"evening": {"at": "2026-12-19T21:05+01:00"}, "sessions": [{"kind": "easy_run"}]}
                        if d == tomorrow else None)
    monkeypatch.setattr(workouts, "for_day", lambda d: {"date": d.isoformat(), "workouts": [
        {"kind": "easy_run", "name": "Easy run (AI coach)", "status": "draft", "in_plan": True},
        {"kind": "gym", "name": "Gym (AI coach)", "status": "skipped", "in_plan": True}]})
    pushed = []

    def push(d, kind, now=False):
        pushed.append((d, kind, now))
        stored(date.fromisoformat(d), **{kind: {"status": "pushed", "event_id": 5}})
    monkeypatch.setattr(workouts, "push", push)
    r = heal.Run(datetime(2026, 12, 19, 20, 30, tzinfo=timezone.utc), state={})   # 21:30 local
    heal.check_calendar(r, TODAY, fetch=lambda d: [])
    assert pushed == [(tomorrow.isoformat(), "easy_run", True)], "the skipped one stays skipped"
    assert "the push had failed; pushed now" in r.message()


def test_no_push_before_the_evening_lock_or_its_grace(monkeypatch):
    tomorrow = TODAY + timedelta(days=1)
    from core import today as today_plan
    monkeypatch.setattr(today_plan, "load", lambda d=None: {"evening": {"at": "2026-12-19T21:05+01:00"}, "sessions": [{"kind": "easy_run"}]}
                        if d == tomorrow else None)
    monkeypatch.setattr(workouts, "for_day", lambda d: pytest.fail("the plan isn't needed"))
    r = heal.Run(datetime(2026, 12, 19, 20, 10, tzinfo=timezone.utc), state={})   # 21:10 local: 5 min after
    heal.check_calendar(r, TODAY, fetch=lambda d: [])
    assert not r.fixed


def test_ours_on_the_calendar_but_not_in_the_plan_is_told_not_deleted(monkeypatch):
    monkeypatch.setattr(workouts, "for_day", lambda d: {"date": d.isoformat(), "workouts": []})
    monkeypatch.setattr(heal, "_delete_event", lambda e: pytest.fail("never deleted"))
    r = run()
    heal.check_calendar(r, TODAY, fetch=lambda d: [ev(TODAY, "vo2", 4, "VO2max (AI coach)")] if d == TODAY else [])
    assert "VO2max is on Intervals.icu for today, but the plan no longer has it" in r.message()


# --- 2. after a new activity ---

def test_missing_activity_synced_after_the_grace(monkeypatch):
    import core.overview
    db = set()
    monkeypatch.setattr(core.overview, "query", lambda sql, p=(): [{"external_id": i} for i in p[0] if i in db])
    synced = []

    def sync(days):
        synced.append(days)
        db.add("i9")
    state = {}
    r = heal.Run(NOW, state=state)
    heal.check_activities(r, TODAY, fetch=lambda a, b: [{"id": "i9"}], sync=sync)
    assert not synced, "just seen missing: the 30-min sync may still bring it"
    r = heal.Run(NOW + timedelta(minutes=heal.MISSING_GRACE_MIN), state=state)
    heal.check_activities(r, TODAY, fetch=lambda a, b: [{"id": "i9"}], sync=sync)
    assert synced == [2] and r.fixed[0]["kind"] == "fresh.sync" and "i9" not in state["missing_since"]
    assert r.message() is None, "a sync is fixed quietly"


# --- 3. stuck work ---

def test_units_a_stopped_timer_and_a_stuck_job(monkeypatch):
    props = {"a.timer": {"ActiveState": "inactive"}, "a.service": {"ActiveState": "inactive"},
             "b.timer": {"ActiveState": "active"},
             "b.service": {"ActiveState": "activating", "ExecMainStartTimestamp": "Sat 2026-12-19 06:00:00 UTC"}}
    r = run()
    heal.check_units(r, show=lambda u, p: props[u], timers=lambda: ["a.timer", "b.timer"])
    keys = [p["key"] for p in r.problems]
    assert keys == ["stuck.timer:a.timer", "stuck.job:b.service"]


def test_systemd_timestamp():
    assert heal._ts("Sat 2026-12-19 09:40:51 UTC") == datetime(2026, 12, 19, 9, 40, 51, tzinfo=timezone.utc)
    assert heal._ts("") is None and heal._ts("n/a") is None


# --- 4. hangs ---

def test_dashboard_down_twice_in_a_row_is_told(monkeypatch):
    state = {}
    show = lambda u, p: {"NRestarts": "0"}
    r = heal.Run(NOW, state=state)
    heal.check_liveness(r, probe=lambda: (False, "ConnectTimeout"), show=show)
    assert not r.problems, "once can be a restart"
    r = heal.Run(NOW + timedelta(minutes=10), state=state)
    heal.check_liveness(r, probe=lambda: (False, "ConnectTimeout"), show=show)
    assert r.problems[0]["key"] == "hang.dashboard"


def test_stale_heartbeat_and_a_watchdog_restart(monkeypatch):
    heal.beat()
    os.utime(heal.HEARTBEAT)
    with open(heal.HEARTBEAT, "w") as f:
        f.write((NOW - timedelta(minutes=30)).isoformat())
    state = {"restarts": {"ai-coach-telegram.service": {"n": 1}, "ai-coach-v1.service": {"n": 0}}}
    r = heal.Run(NOW, state=state)
    heal.check_liveness(r, probe=lambda: (True, "HTTP 200"),
                        show=lambda u, p: {"NRestarts": "2" if "telegram" in u else "0", "Result": "watchdog"})
    assert [p["key"] for p in r.problems] == ["hang.telegram"]
    assert "Telegram bot stopped responding or crashed and was restarted" in r.message()


def test_watchdog_pings_systemd(tmp_path, monkeypatch):
    path = str(tmp_path / "notify.sock")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(path)
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    monkeypatch.setenv("WATCHDOG_USEC", "300000000")
    monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))
    assert watchdog.interval() == 100
    assert watchdog.ping()
    assert sock.recv(64) == b"WATCHDOG=1"
    sock.close()
    monkeypatch.setenv("WATCHDOG_PID", "1")
    assert watchdog.interval() is None, "the watchdog is for another process"
    monkeypatch.delenv("NOTIFY_SOCKET")
    assert not watchdog.notify("WATCHDOG=1")


# --- 2026-12-19: a skipped gym session stayed on Intervals.icu ---

def lock(day: date, kinds: list[str], at: str = "2026-12-18T17:35+01:00") -> dict:
    return {"date": day.isoformat(), "sessions": [{"kind": k} for k in kinds],
            "history": [{"at": at, "sessions": ""}]}


def test_a_workout_the_lock_dropped_is_removed_from_intervals_even_yesterday(monkeypatch):
    """12-18: an availability change made the day Rest after the CS test; the pushed gym session stayed
    on Intervals.icu. The CS test, done and paired, stays."""
    yesterday = TODAY - timedelta(days=1)
    from core import today as today_plan
    monkeypatch.setattr(today_plan, "load", lambda d=None: lock(yesterday, []) if d == yesterday else None)
    monkeypatch.setattr(heal, "_done_sports", lambda d: {"run"})
    stored(yesterday, gym_legs={"status": "pushed", "event_id": 76, "sport": "gym", "name": "Gym - heavy legs"},
           run_test={"status": "pushed", "event_id": 74, "sport": "run", "name": "CS test (AI coach)"})
    cal = {yesterday: [ev(yesterday, "gym_legs", 76, "Gym - heavy legs"),
                       {**ev(yesterday, "run_test", 74, "CS test (AI coach)"), "paired_activity_id": "i224367746"}]}
    deleted = []
    monkeypatch.setattr(heal, "_delete_event", deleted.append)
    monkeypatch.setattr(workouts, "for_day", lambda d: pytest.fail("no plan needed for yesterday"))
    r = run()
    heal.check_calendar(r, TODAY, fetch=lambda d: cal.get(d, []))
    assert deleted == [76]
    left = workouts._load(yesterday)["workouts"]
    assert "gym_legs" not in left and left["run_test"]["status"] == "pushed"
    assert "Gym - heavy legs (yesterday) was dropped from the plan" in r.message()


def test_a_dropped_workout_waits_while_the_change_is_fresh_and_never_without_a_lock(monkeypatch):
    from core import today as today_plan
    stored(TODAY, gym_legs={"status": "pushed", "event_id": 76, "sport": "gym"})
    cal = {TODAY: [ev(TODAY, "gym_legs", 76)]}
    monkeypatch.setattr(heal, "_done_sports", lambda d: set())
    monkeypatch.setattr(heal, "_delete_event", lambda e: pytest.fail("not deleted"))
    monkeypatch.setattr(workouts, "for_day", lambda d: {"date": d.isoformat(), "workouts": [
        {"kind": "gym_legs", "status": "pushed", "in_plan": True}]})
    monkeypatch.setattr(today_plan, "load", lambda d=None: lock(TODAY, [], at="2026-12-19T10:55+01:00")
                        if d == TODAY else None)                     # changed 5 min before NOW (11:00 local)
    heal.check_calendar(run(), TODAY, fetch=lambda d: cal.get(d, []))
    monkeypatch.setattr(today_plan, "load", lambda d=None: None)    # no lock: only the plan, which may be rebuilding
    heal.check_calendar(run(), TODAY, fetch=lambda d: cal.get(d, []))


def test_a_session_the_sync_missed_gets_its_intervals_quietly(monkeypatch):
    import core.overview
    from core import session_analysis
    db = set()
    asked = []

    def pending(days, now, settle_min):
        asked.append(settle_min)
        return [i for i in ["i7"] if i not in db]
    monkeypatch.setattr(session_analysis, "pending", pending)
    monkeypatch.setattr(core.overview, "query", lambda sql, p=(): [{"external_id": i} for i in p[0] if i in db])
    state = {}
    r = heal.Run(NOW, state=state)
    heal.check_sessions(r, sync=lambda: db.add("i7"))
    assert asked == [heal.SESSIONS_SETTLED_MIN] and r.fixed[0]["kind"] == "fresh.sessions" and r.message() is None
    db.clear()                                   # a recording without streams: tried once, not every 10 min
    r = heal.Run(NOW + timedelta(minutes=10), state=state)
    heal.check_sessions(r, sync=lambda: None)
    assert not r.fixed and not r.problems
