"""
Fitness tests read from the session's real intervals (core/session_analysis.py), every result kept in
fitness_tests with its inputs - and, when it can't be used, why, in words (2026-12-19: the CS test
of 18 Dec was dropped as "no plausible critical speed" with a list of possible causes, when its own
numbers said exactly what happened: the 3 min was barely faster than the 9 min).

- Recognised by the planned workout's name first (Strava's name sync renames activities, e.g. "CS
  test 3+9 min" -> "Morning Run"), then the activity's own names.
- cs (run): the most distance in exactly the planned 3 and 9 min, each inside its detected effort
  (so the 3-min best can't come from inside the 9 min). Critical speed and D' (core/thresholds.py
  critical_speed). Not usable: the reason, and what the test still says (critical speed is a bit
  slower than the long effort's pace).
- ramp (ride): the best 1 min, and 75% of it beside the FTP set on Intervals.icu (which stays the training FTP).
- ftp20 (ride): the 20-min effort, FTP = 95% of it.
- durability (ride): the all-out effort after the pre-load - its power, the kJ before it, and the
  share of the best fresh 20 min (90 days before) it kept.

One Telegram per new result of the last 3 days (core/notify.py: never at night), so a backfill
doesn't send old ones. core/thresholds.py reads the CS result for the run paces.
"""
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from core.db import get_connection
from core.overview import query

logger = logging.getLogger("AI_COACH_V1.fitness_tests")

TELL_DAYS = 3
RAMP_RE = re.compile(r"\bramp\b", re.I)
FTP20_RE = re.compile(r"\bftp\b[^.;:+]{0,20}\btest\b|\b20[ -]?min(?:ute)?s? (?:ftp )?test\b", re.I)
DURABILITY_RE = re.compile(r"durability", re.I)
CS_MIN_GAP = 1.03          # the short effort must be at least 3% faster than the long one


def _pace(speed: float) -> str:
    sec = round(1000 / speed)
    return f"{sec // 60}:{sec % 60:02d}"


def kind_of(names: list[str], sport: str) -> str | None:
    from core.schedule import RUN_TEST_NAME
    text = " | ".join(n for n in names if n)
    if sport == "run":
        return "cs" if RUN_TEST_NAME.search(text) else None
    if sport != "ride":
        return None
    if DURABILITY_RE.search(text):
        return "durability"
    if RAMP_RE.search(text):
        return "ramp"
    if FTP20_RE.search(text):
        return "ftp20"
    return None


def best_window(x: list[float], length: int, a: int = 0, b: int | None = None) -> tuple[float, int] | None:
    """(highest mean over `length` seconds inside [a, b), its start)."""
    b = len(x) if b is None else min(b, len(x))
    a = max(0, a)
    if b - a < length:
        return None
    s = sum(x[a:a + length])
    best, at = s, a
    for t in range(a + 1, b - length + 1):
        s += x[t + length - 1] - x[t - 1]
        if s > best:
            best, at = s, t
    return best / length, at


def best_distance(dist: list[float], length: int, a: int, b: int) -> float | None:
    """The most distance covered in `length` seconds inside [a, b)."""
    a, b = max(0, a), min(len(dist) - 1, b)
    if b - a < length:
        return None
    return max(dist[t + length] - dist[t] for t in range(a, b - length + 1))


def cs(efforts: list[dict], ps: dict) -> dict:
    """{valid, result, inputs, reason} from the two longest work efforts (planned 3 and 9 min)."""
    from core.thresholds import CS_PLAUSIBLE, D_PRIME_PLAUSIBLE, critical_speed
    work = sorted([r for r in efforts if r["kind"] == "work" and r["duration_sec"] >= 90],
                  key=lambda r: -(r.get("planned_sec") or r["duration_sec"]))[:2]
    dist = ps.get("distance")
    if len(work) < 2 or not dist:
        return {"valid": False, "result": {}, "inputs": {"efforts_found": len(work)},
                "reason": "the two all-out efforts weren't found in the recording"}
    long_, short = work[0], work[1]
    t1, t2 = short.get("planned_sec") or short["duration_sec"], long_.get("planned_sec") or long_["duration_sec"]
    d1 = best_distance(dist, t1, short["start_sec"] - 15, short["end_sec"] + 15)
    d2 = best_distance(dist, t2, long_["start_sec"] - 15, long_["end_sec"] + 15)
    if not d1 or not d2:
        return {"valid": False, "result": {}, "inputs": {}, "reason": "no distance recorded for the efforts"}
    v1, v2 = d1 / t1, d2 / t2
    inputs = {"short_sec": t1, "short_m": round(d1), "short_pace": _pace(v1), "long_sec": t2, "long_m": round(d2),
              "long_pace": _pace(v2), "short_hr": short.get("avg_hr"), "long_hr": long_.get("avg_hr")}
    speed = (d2 - d1) / (t2 - t1)
    d_prime = d1 - speed * t1
    result = {"cs": round(speed, 3), "pace": _pace(speed) if speed > 0 else None, "d_prime": round(d_prime),
              "cs_slower_than": _pace(v2)}
    ok = critical_speed(d1, d2) if (t1, t2) == (180, 540) else (
        {"cs": speed, "d_prime": d_prime} if CS_PLAUSIBLE[0] <= speed <= CS_PLAUSIBLE[1]
        and D_PRIME_PLAUSIBLE[0] <= d_prime <= D_PRIME_PLAUSIBLE[1] and v1 > v2 else None)
    if ok:
        return {"valid": True, "result": result, "inputs": inputs, "reason": None}
    if v1 < v2 * CS_MIN_GAP:
        reason = (f"the {t1 // 60} min ({round(d1)} m, {_pace(v1)}/km) was barely faster than the {t2 // 60} min "
                  f"({round(d2)} m, {_pace(v2)}/km) - the two were run at about the same pace, but the test needs each "
                  f"one at the fastest pace held for its own length, so the 3 min comes out 5-10% faster per km; "
                  f"D' came out {round(d_prime)} m")
    else:
        reason = (f"D' came out {round(d_prime)} m (plausible {D_PRIME_PLAUSIBLE[0]}-{D_PRIME_PLAUSIBLE[1]} m) - "
                  "hills, a pause or a GPS problem in one of the efforts")
    return {"valid": False, "result": result, "inputs": inputs, "reason": reason}


def ramp(ps: dict, set_ftp: float | None = None) -> dict:
    w = ps.get("watts")
    best = best_window(w, 60) if w else None
    if not best or best[0] <= 0:
        return {"valid": False, "result": {}, "inputs": {}, "reason": "no power recorded"}
    return {"valid": True, "result": {"best_1min_w": round(best[0]), "ftp": round(best[0] * 0.75),
                                      "set_ftp": round(set_ftp) if set_ftp else None},
            "inputs": {"best_1min_start_sec": best[1]}, "reason": None}


def ftp20(efforts: list[dict], ps: dict) -> dict:
    w = ps.get("watts")
    work = [r for r in efforts if r["kind"] == "work" and (r.get("planned_sec") or r["duration_sec"]) >= 900]
    seg = max(work, key=lambda r: r["duration_sec"]) if work else None
    best = best_window(w, 1200, seg["start_sec"] - 30, seg["end_sec"] + 30) if (w and seg) else (best_window(w, 1200) if w else None)
    if not best or best[0] <= 0:
        return {"valid": False, "result": {}, "inputs": {}, "reason": "no 20-min effort with power found"}
    return {"valid": True, "result": {"best_20min_w": round(best[0]), "ftp": round(best[0] * 0.95)},
            "inputs": {"start_sec": best[1]}, "reason": None}


def durability(efforts: list[dict], ps: dict, a: dict) -> dict:
    w = ps.get("watts")
    work = [r for r in efforts if r["kind"] == "work" and r["duration_sec"] >= 600]
    if not w or not work:
        return {"valid": False, "result": {}, "inputs": {}, "reason": "the effort after the pre-load wasn't found"}
    seg = max(work, key=lambda r: r["start_sec"])
    length = min(1200, seg.get("planned_sec") or seg["duration_sec"])
    best = best_window(w, length, seg["start_sec"] - 30, seg["end_sec"] + 30)
    kj_before = round(sum(w[:best[1]]) / 1000)
    ref = query("""
        SELECT MAX(b.value) AS w FROM activity_bests b JOIN activities x ON x.external_id = b.external_id
        WHERE b.sport = 'ride' AND b.key = 1200 AND x.superseded_by IS NULL AND x.external_id <> %s
          AND x.start_time BETWEEN %s AND %s;
    """, (a["external_id"], a["start_time"] - timedelta(days=90), a["start_time"]))
    fresh = ref[0]["w"] if ref and ref[0]["w"] else None
    result = {"effort_w": round(best[0]), "effort_min": round(length / 60), "kj_before": kj_before}
    if fresh and length == 1200:
        result.update(fresh_20min_w=round(fresh), kept_pct=round(best[0] / fresh * 100, 1))
    return {"valid": True, "result": result, "inputs": {"start_sec": best[1]}, "reason": None}


def message(kind: str, day, t: dict) -> str:
    d = f"{day:%d.%m.}"
    r = t["result"]
    if kind == "cs":
        if t["valid"]:
            return (f"🧪 CS test {d}: critical speed {r['pace']}/km (D' {r['d_prime']} m), from "
                    f"{t['inputs']['short_m']} m in 3 min and {t['inputs']['long_m']} m in 9 min. The sub-threshold "
                    "runs get paces from it.")
        tail = (f" What it does say: your critical speed is a little slower than {r['cs_slower_than']}/km."
                if r.get("cs_slower_than") else "")
        return (f"🧪 CS test {d} not usable: {t['reason']}.{tail} Run paces stay on heart rate; the test calendar "
                "plans the next one: there the 3 min is run at the fastest pace you can hold for 3 min (about a 1500 m "
                "race effort, 5-10% faster than the 9 min), and the 9 min at the fastest you can hold for 9 min.")
    if kind == "ramp" and t["valid"]:
        vs = f"; the FTP set on Intervals.icu is {r['set_ftp']} W" if r.get("set_ftp") else ""
        return f"🧪 Ramp test {d}: best 1 min {r['best_1min_w']} W -> {r['ftp']} W by the 75% rule{vs}."
    if kind == "ftp20" and t["valid"]:
        return f"🧪 FTP test {d}: 20 min at {r['best_20min_w']} W -> FTP {r['ftp']} W (95%)."
    if kind == "durability" and t["valid"]:
        kept = (f", {r['kept_pct']}% of your best fresh 20 min ({r['fresh_20min_w']} W)" if r.get("kept_pct") else "")
        return f"🧪 Durability test {d}: {r['effort_w']} W for {r['effort_min']} min after {r['kj_before']} kJ{kept}."
    return f"🧪 {kind} test {d} not usable: {t['reason']}."


def read(a: dict, analysis: dict, ps: dict) -> dict | None:
    """Recognises a test session, computes its result, stores it and tells the athlete once."""
    from core.session_analysis import _sport
    sport = _sport(a["type"])
    plan = analysis.get("plan") or {}
    raw = a.get("raw_payload") or {}
    kind = kind_of([plan.get("name"), a.get("name"), raw.get("name")], sport)
    if not kind:
        return None
    rows = analysis.get("intervals") or []
    t = (cs(rows, ps) if kind == "cs" else ramp(ps, a.get("ftp_at_time")) if kind == "ramp" else ftp20(rows, ps) if kind == "ftp20"
         else durability(rows, ps, a))
    day = a["start_time"].astimezone().date()
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO fitness_tests (external_id, kind, day, valid, result, inputs, reason)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (external_id, kind) DO UPDATE SET valid = EXCLUDED.valid, result = EXCLUDED.result,
                               inputs = EXCLUDED.inputs, reason = EXCLUDED.reason
                           RETURNING told_at;""",
                        (a["external_id"], kind, day, t["valid"], json.dumps(t["result"]), json.dumps(t["inputs"]),
                         t["reason"]))
            told = cur.fetchone()["told_at"]
            fresh = a["start_time"] >= datetime.now(timezone.utc) - timedelta(days=TELL_DAYS)
            if told is None and fresh:
                from core.db import load_env
                from core.notify import notify_telegram
                notify_telegram(load_env(), message(kind, day, t), source="fitness_tests")
            if told is None:   # an old one (backfill) counts as told: never sent late
                cur.execute("UPDATE fitness_tests SET told_at = now() WHERE external_id = %s AND kind = %s;",
                            (a["external_id"], kind))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"{kind} test {a['external_id']}: valid={t['valid']} {t['result']} {t['reason'] or ''}")
    return {"kind": kind, **t}


def latest(kind: str, valid_only: bool = False) -> dict | None:
    rows = query(f"""SELECT * FROM fitness_tests WHERE kind = %s {"AND valid" if valid_only else ""}
                     ORDER BY day DESC LIMIT 1;""", (kind,))
    return rows[0] if rows else None


def for_day(kind: str, day) -> dict | None:
    rows = query("SELECT * FROM fitness_tests WHERE kind = %s AND day = %s ORDER BY created_at DESC LIMIT 1;",
                 (kind, day))
    return rows[0] if rows else None
