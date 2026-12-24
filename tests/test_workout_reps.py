"""The main set as built = its name = the plan (2026-12-24: "Sweet spot 2x12" on a 45 min day went
to Intervals.icu with one rep, under the name 2x12; the athlete rode it from the watch).

- a time limit takes the reps last, and not below the type's floor while anything else can go;
- a rep that does go is in the name and in the workout's notes;
- main_set_problems finds a workout whose steps don't match its name or plan (self-check, self-heal).
"""
import json
from datetime import date, datetime, timezone

from core import heal, workouts

SS = "Sweet spot 2x12 min at 210-225 W, 5 min easy between (~55 min)"


def ride(detail: str = SS, kind: str = "bike_q") -> dict:
    return {"sport": "ride", "kind": kind, "title": "Bike quality", "pinned": False, "hard": True, "detail": detail}


def build(detail: str = SS, max_min: int | None = None) -> dict:
    return workouts.build_workout(ride(detail), {"date": "2026-12-24", "max_minutes": max_min}, {})


def steps(w: dict) -> list:
    return workouts.parse_check(workouts._steps(w["description"]))[1]


def test_45_min_keeps_both_reps_the_last_easy_part_is_the_cool_down():
    w = build(max_min=45)
    assert w["name"].startswith("Sweet spot 2x12 min")
    assert (2, [720, 300]) in steps(w)
    assert w["moving_time_sec"] <= 45 * 60
    assert "Cooldown" not in w["description"]
    assert workouts.main_set_problems(w) == []


def test_tighter_limit_shortens_the_easy_parts_before_a_rep():
    w = build(max_min=40)
    assert (2, [720, 180]) in steps(w) and w["moving_time_sec"] <= 40 * 60
    assert "fewer" not in w["description"]


def test_a_rep_dropped_is_in_the_name_and_the_notes():
    w = build(max_min=30)
    assert w["name"].startswith("Sweet spot 1x12 min")
    assert "only 30 min today: 1 rep fewer (2x12 -> 1x12)" in w["description"]
    assert w["moving_time_sec"] <= 30 * 60
    assert workouts.main_set_problems(w) == []


def test_no_limit_unchanged():
    w = build()
    assert (2, [720, 300]) in steps(w) and "Cooldown" in w["description"]
    assert w["moving_time_sec"] == (15 + 2 * 17 + 10) * 60


def test_hill_jog_down_is_never_shortened():
    w = workouts.build_workout({"sport": "run", "kind": "run_q", "title": "Run quality", "pinned": False,
                                "hard": True, "detail": "Hills 8x60 s hard uphill, jog down"},
                               {"date": "2026-12-24", "max_minutes": 35}, {})
    jog = [st for r, st in steps(w) if 60 in st]
    assert jog and all(st[1] == 90 for st in jog)


def test_the_workout_sent_on_2026_12_24_is_flagged():
    sent = {"sport": "ride", "kind": "bike_q", "structured": True, "pinned": False,
            "name": "Sweet spot 2x12 min (AI coach)", "plan_detail": SS,
            "description": "amber readiness: one rep fewer (3x12 -> 2x12), start with the warm-up test\n\n"
                           "Warmup\n- 10m Ramp 50-75% 90rpm\n\nMain set\n- 12m 88-94%\n- Easy 5m 55%\n\n"
                           "Cooldown\n- 5m 50%"}
    assert workouts.main_set_problems(sent) == ["the name says 2x12 min, the steps have 1",
                                                "the plan says 2x12 min, the steps have 1"]


def test_a_change_the_notes_explain_is_not_flagged():
    done = {"sport": "ride", "kind": "bike_q", "structured": True, "pinned": False,
            "name": "Sweet spot 3x12 min (AI coach)", "plan_detail": SS,
            "description": "done as ridden: one rep more than planned (2x12 -> 3x12)\n\n"
                           "Warmup\n- 10m Ramp 50-75% 90rpm\n\nMain set 3x\n- 12m 88-94%\n- Easy 5m 55%"}
    assert workouts.main_set_problems(done) == []


def test_every_planned_kind_builds_as_named():
    for detail in (SS, "VO2max 5x3 min at 280-310 W, equal easy recoveries (~55 min)",
                   "Threshold 3x10 min at 240-255 W, 5 min easy between (~65 min)",
                   "Tempo 2x20 min at 190-215 W, 5 min easy between (~75 min)"):
        for max_min in (None, 60, 45, 35):
            w = build(detail, max_min)
            assert workouts.main_set_problems(w) == [], (detail, max_min, w["description"])


# --- self-heal: sent again when Intervals.icu has the wrong steps ---

def test_heal_resends_a_workout_whose_steps_lost_a_rep(tmp_path, monkeypatch):
    monkeypatch.setattr(workouts, "STATE_DIR", str(tmp_path / "workouts"))
    monkeypatch.setattr(heal, "STATE_DIR", str(tmp_path / "heal"))
    monkeypatch.setattr(heal, "REPAIRS", str(tmp_path / "heal" / "repairs.jsonl"))
    monkeypatch.setattr(heal, "_done_sports", lambda d: set())
    day = date(2026, 12, 24)
    bad = "Warmup\n- 10m Ramp 50-75% 90rpm\n\nMain set\n- 12m 88-94%\n- Easy 5m 55%\n\nCooldown\n- 5m 50%"
    w = {"kind": "bike_q", "sport": "ride", "structured": True, "pinned": False, "status": "pushed", "event_id": 5,
         "name": "Sweet spot 2x12 min (AI coach)", "plan_detail": SS, "description": bad}
    workouts._save({"date": day.isoformat(), "workouts": {"bike_q": w}})
    good = build(max_min=45)

    def push(d, kind, now=False):
        s = workouts._load(date.fromisoformat(d))
        s["workouts"][kind].update(name=good["name"], description=good["description"])
        workouts._save(s)
    monkeypatch.setattr(workouts, "push", push)
    r = heal.Run(datetime(2026, 12, 24, 7, 30, tzinfo=timezone.utc), state={})
    events = {"bike_q": [{"id": 5, "name": w["name"], "description": bad}]}
    heal._check_steps(r, day, day, workouts._load(day)["workouts"], events)
    assert r.fixed and "didn't match the plan" in r.fixed[0]["text"] and not r.problems
    assert workouts.main_set_problems(workouts._load(day)["workouts"]["bike_q"]) == []


def test_heal_leaves_a_done_or_paired_workout_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(workouts, "STATE_DIR", str(tmp_path / "workouts"))
    day = date(2026, 12, 24)
    bad = "Main set\n- 12m 88-94%"
    w = {"kind": "bike_q", "sport": "ride", "structured": True, "pinned": False, "status": "pushed", "event_id": 5,
         "name": "Sweet spot 2x12 min (AI coach)", "plan_detail": SS, "description": bad}
    r = heal.Run(datetime(2026, 12, 24, 7, 30, tzinfo=timezone.utc), state={})
    heal._check_steps(r, day, day, {"bike_q": w}, {"bike_q": [{"id": 5, "paired_activity_id": "i1", "description": bad}]})
    monkeypatch.setattr(heal, "_done_sports", lambda d: {"ride"})
    heal._check_steps(r, day, day, {"bike_q": w}, {"bike_q": [{"id": 5, "description": bad}]})
    assert not r.fixed and not r.problems
