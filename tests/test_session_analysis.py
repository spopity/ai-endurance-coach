"""The real intervals of a session (core/session_analysis.py) and the fitness tests read from them
(core/fitness_tests.py): the planned workout laid over the effort, not the watch's laps."""
import random

from core import fitness_tests as F
from core import session_analysis as S

# The CS test of 18 Dec 2026 as planned on Intervals.icu (event 170239874).
CS_DOC = {"steps": [
    {"text": "Easy", "duration": 900, "warmup": True, "hr": {"units": "hr_zone", "value": 2}},
    {"reps": 4, "steps": [{"text": "Stride", "duration": 20, "hr": {"units": "hr_zone", "value": 5}},
                          {"text": "Walk/jog", "duration": 40, "hr": {"units": "hr_zone", "value": 1}}]},
    {"text": "All-out 3 min, even pace", "duration": 180, "hr": {"units": "hr_zone", "value": 5}},
    {"text": "Easy jog or walk - full recovery", "duration": 1200, "hr": {"units": "hr_zone", "value": 1}},
    {"text": "All-out 9 min, even pace - same route", "duration": 540, "hr": {"units": "hr_zone", "value": 5}},
    {"duration": 600, "cooldown": True, "hr": {"units": "hr_zone", "value": 1}},
]}


def recording(blocks, seed=1):
    """1-s streams from [(seconds, speed m/s, hr)]: a little noise, 1 km laps nowhere in sight."""
    rnd = random.Random(seed)
    t, v, hr, dist = [], [], [], []
    d = 0.0
    for sec, speed, bpm in blocks:
        for _ in range(sec):
            s = max(0.0, speed + rnd.uniform(-0.08, 0.08))
            d += s
            t.append(len(t))
            v.append(s)
            hr.append(bpm + rnd.uniform(-2, 2))
            dist.append(d)
    return {"time": t, "velocity_smooth": v, "heartrate": hr, "distance": dist, "cadence": [85] * len(t)}


def cs_session(short_speed=3.9, long_speed=3.7, warmup=930):
    strides = []
    for _ in range(4):
        strides += [(20, 3.6, 155), (40, 2.8, 150)]
    return recording([(warmup, 2.85, 140)] + strides + [(180, short_speed, 166), (1250, 2.55, 138),
                                                       (540, long_speed, 169), (600, 2.2, 138)])


def test_the_plan_is_flattened_with_repeats_and_kinds():
    steps = S.flatten(CS_DOC)
    assert len(steps) == 13
    assert [s["kind"] for s in steps[:3]] == ["warmup", "work", "recovery"]
    assert steps[9]["label"].startswith("All-out 3") and steps[9]["kind"] == "work" and steps[9]["sec"] == 180
    assert steps[10]["kind"] == "recovery" and steps[12]["kind"] == "cooldown"
    assert steps[9]["target"] == "Z5 (HR zone)"


def test_a_distance_step_cant_be_laid_over_time():
    assert S.flatten({"steps": [{"text": "1 km hard", "distance": 1000}]}) is None


def test_the_code_matcher_finds_the_3_and_9_min_whatever_the_warm_up():
    ps = S.per_second(cs_session(warmup=1100))       # warmed up 3 min longer than planned
    eff, name = S.effort_of(ps, "run")
    assert name == "speed"
    steps = S.flatten(CS_DOC)
    segs = S.refine(steps, S.align_code(steps, eff), eff)
    three, nine = segs[9], segs[11]
    assert abs(three[1] - three[0] - 180) <= 6 and abs(nine[1] - nine[0] - 540) <= 6
    assert abs(three[0] - (1100 + 240)) <= 6          # after the strides, not inside them
    assert S.score(steps, segs, eff) >= S.MIN_SCORE


def test_analyze_stores_one_block_per_effort_with_distance_and_pace(monkeypatch):
    stored = {}
    monkeypatch.setattr(S, "load_activity", lambda i: {"external_id": i, "type": "Run", "ftp_at_time": None,
                                                       "raw_payload": {}, "start_time": None})
    monkeypatch.setattr(S, "_store", lambda a, r: stored.update(r))
    r = S.analyze("x", use_ai=False, streams=cs_session(), event={"id": 1, "name": "CS test 3+9 min",
                                                                   "workout_doc": CS_DOC}, store_result=False)
    work = [x for x in r["intervals"] if x["kind"] == "work"]
    assert len(work) == 6 and r["method"] == "plan+code"
    nine = work[-1]
    assert abs(nine["distance_m"] - 540 * 3.7) < 40 and 265 < nine["pace_sec_per_km"] < 275
    assert nine["avg_cadence"] == 170                  # a run's cadence in steps per minute
    assert r["metrics"]["reps_compared"] == "4 x 20 s"


def test_the_ai_answer_is_checked_before_use():
    assert S.parse_ai('```json\n{"steps": [{"i": 0, "start": 0, "end": 900}, {"i": 1, "start": 900, "end": 920}]}```',
                      3, 3000) == [(0, 900), (900, 920), None]
    assert S.parse_ai('{"steps": [{"i": 0, "start": 0, "end": 900}, {"i": 1, "start": 100, "end": 200}]}',
                      2, 3000) is None             # overlapping steps: not used
    assert S.parse_ai("I can't tell", 2, 3000) is None


def test_a_bad_ai_answer_loses_to_the_code(monkeypatch):
    steps = S.flatten(CS_DOC)
    monkeypatch.setattr(S, "align_ai", lambda *a: [(i * 100, i * 100 + 50) for i in range(len(steps))])
    monkeypatch.setattr(S, "load_activity", lambda i: {"external_id": i, "type": "Run", "ftp_at_time": None,
                                                       "raw_payload": {}, "start_time": None})
    r = S.analyze("x", use_ai=True, streams=cs_session(), event={"id": 1, "name": "CS", "workout_doc": CS_DOC},
                  store_result=False)
    assert r["method"] == "plan+code"


def test_an_unplanned_session_keeps_only_its_clear_efforts():
    ps = S.per_second(recording([(600, 2.8, 140), (240, 3.8, 165), (300, 2.8, 145), (240, 3.8, 167), (600, 2.8, 142)]))
    eff, name = S.effort_of(ps, "run")
    found = S.efforts(eff, name)
    work = [f for f in found if f["kind"] == "work"]
    assert len(work) == 2 and all(abs((f["seg"][1] - f["seg"][0]) - 240) <= 15 for f in work)
    steady = S.per_second(recording([(3000, 2.8, 140)]))
    assert S.efforts(S.effort_of(steady, "run")[0], "speed") is None


def test_a_cs_test_too_close_together_says_why():
    ps = S.per_second(cs_session(short_speed=3.8, long_speed=3.76))
    rows = [{"kind": "work", "planned_sec": 180, "duration_sec": 180, "start_sec": 1170, "end_sec": 1350,
             "avg_hr": 166},
            {"kind": "work", "planned_sec": 540, "duration_sec": 540, "start_sec": 2600, "end_sec": 3140, "avg_hr": 169}]
    t = F.cs(rows, ps)
    assert not t["valid"] and "barely faster" in t["reason"] and t["result"]["cs_slower_than"]
    assert "not usable" in F.message("cs", __import__("datetime").date(2026, 12, 18), t)


def test_a_good_cs_test_gives_critical_speed():
    ps = S.per_second(cs_session(short_speed=4.2, long_speed=3.8))
    rows = [{"kind": "work", "planned_sec": 180, "duration_sec": 180, "start_sec": 1170, "end_sec": 1350},
            {"kind": "work", "planned_sec": 540, "duration_sec": 540, "start_sec": 2600, "end_sec": 3140}]
    t = F.cs(rows, ps)
    assert t["valid"] and 3.55 < t["result"]["cs"] < 3.7 and 100 < t["result"]["d_prime"] < 200


def test_tests_are_recognised_by_the_planned_name_after_strava_renamed_them():
    assert F.kind_of(["CS test 3+9 min (AI coach)", "Morning Run"], "run") == "cs"
    assert F.kind_of(["Morning Run"], "run") is None
    assert F.kind_of(["TrainingPeaks Virtual - Workout: FTP ramp test (AI coach)"], "ride") == "ramp"
    assert F.kind_of(["Durability test (AI coach)"], "ride") == "durability"


def test_a_ramp_to_failure_is_laid_on_the_clock_and_stops_where_the_athlete_did():
    doc = {"steps": [{"text": "Easy", "duration": 300, "warmup": True, "power": {"units": "w", "value": 120}}]
           + [{"duration": 60, "power": {"units": "w", "value": w}} for w in range(160, 420, 20)]
           + [{"duration": 300, "cooldown": True, "power": {"units": "w", "value": 100}}]}
    steps = S.flatten(doc, 280)
    watts = [0.0] * 30 + [120.0] * 300                 # started 30 s late
    for w in range(160, 360, 20):                       # failed at the 360 W step
        watts += [float(w)] * 60
    watts += [100.0] * 400
    segs = S.align_clock(steps, watts)
    work = [i for i, s in enumerate(steps) if s["kind"] == "work"]
    done = [i for i in work if segs[i]]
    assert segs[0][0] == 30
    assert steps[done[-1]]["target"] == "340 W" and all(segs[i] is None for i in work if i > done[-1])
    assert segs[-1][0] == segs[done[-1]][1]            # the cool-down starts where the ramp stopped
    assert S.score(steps, segs, watts) >= S.MIN_SCORE
