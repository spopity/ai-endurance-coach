"""
The real intervals of a session (2026-12-19, the athlete's request after the CS test: "the 9 minute
interval is clearly visible in the graph ... you don't need to take the split caused by the 1 km
distance").

The watch's laps mix the workout's steps with automatic 1 km splits (the CS test's 9 minutes came
out as 1000 m + 998 m + 30 m), so they are not used. Instead the planned workout - the Intervals.icu
event the activity is paired with, its steps and durations - is laid over the effort, second by
second (speed for a run, power for a ride, heart rate when there is neither):

- Gemini gets the plan and the recording as one line per 10 s and says where each step really
  started and ended, judging by the effort (a longer warm-up, a recovery cut short, a pause).
- A code matcher does the same on its own: each work step goes to the first window, after the
  previous one, whose effort is close to the best in reach.
- Code checks both (do the work steps stand out from what's around them, are their lengths close to
  the plan), keeps the better, and trims each work step's edges to where the effort really rises
  and drops. So a model's guess never goes in unchecked, and nothing depends on the model alone.
- A session without a plan: the clear efforts (sustained well above the session's easy level)
  are found by code.

Stored per session (db/migrations/025): the planned workout on the activity row (planned name,
load, duration, steps, compliance), the intervals (activity_intervals: distance, pace, speed, HR,
power, NP, cadence each), and what happens inside the session (activity_analysis: kJ before the
first work interval, decoupling of the longest steady stretch only, HR drift and fade from the
first to the last rep). Fitness tests are read from the intervals (core/fitness_tests.py).

sync() runs after every data sync (new activities); analyze() also runs on demand when the coach
asks for an older activity's detail (get_activity_details); scripts/backfill_sessions.py fills the
history.
"""
import json
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone

import requests

from core.db import get_connection, load_env
from core.overview import query
from core.plan import RIDE_TYPES, RUN_TYPES

logger = logging.getLogger("AI_COACH_V1.session_analysis")

API = "https://intervals.icu/api/v1"
METHOD_VERSION = 1
WORK_INTENSITY = 3.5      # a step at or above this (zone-like scale 1-7) is a work step
AI_SECONDS_PER_LINE = 10  # the profile the model reads
AI_MAX_LINES = 900
AI_BELOW = 0.85           # the model is asked only when code matched the plan worse than this
MIN_SCORE = 0.3           # below this neither matcher found the plan in the effort
PLANNED_SINCE = date(2026, 11, 1)  # the first planned workout on Intervals.icu (paired from 23 Nov 2026)
SETTLE_MIN = 20           # after import before a session is analysed (Intervals.icu pairs it first)
EFFORT_MIN_SEC = 40       # an unplanned effort lasts at least this long
EFFORT_MAX_BLOCKS = 30    # more than this = a hilly or stop-and-go session, not efforts


# --- Intervals.icu ---

def _get(path: str, params: dict | None = None, timeout: int = 60):
    env = load_env()
    r = requests.get(f"{API}{path.replace('{athlete}', str(env['INTERVALS_ATHLETE_ID']))}", params=params or {},
                     auth=("API_KEY", env["INTERVALS_API_KEY"]), timeout=timeout)
    r.raise_for_status()
    return r.json()


def fetch_event(event_id) -> dict | None:
    try:
        return _get(f"/athlete/{{athlete}}/events/{int(event_id)}")
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"Planned event {event_id} unavailable: {e}")
        return None


def find_event(a: dict) -> dict | None:
    """The planned workout of activity `a`: the event Intervals.icu paired it with, else the only
    workout of the same sport planned that day."""
    raw = a.get("raw_payload") or {}
    if raw.get("paired_event_id"):
        ev = fetch_event(raw["paired_event_id"])
        if ev and ev.get("workout_doc"):
            return ev
    day = a["start_time"].astimezone().date() if a.get("start_time") else None
    if not day or day < PLANNED_SINCE:   # no workouts were planned on Intervals.icu before the AI coach
        return None
    try:
        events = _get("/athlete/{athlete}/events", {"oldest": day.isoformat(), "newest": day.isoformat(),
                                                    "category": "WORKOUT"})
    except requests.RequestException:
        return None
    sport = _sport(a["type"])
    same = [e for e in events if _sport(e.get("type") or "") == sport and (e.get("workout_doc") or {}).get("steps")]
    return same[0] if len(same) == 1 else None


def _sport(t: str) -> str | None:
    return "run" if t in RUN_TYPES else "ride" if t in RIDE_TYPES else None


def fetch_streams(external_id: str) -> dict:
    data = _get(f"/activity/{external_id}/streams.json",
                {"types": "time,distance,velocity_smooth,heartrate,watts,cadence"}, timeout=90)
    return {s["type"]: s.get("data") or [] for s in data}


# --- the plan ---

def _mid(t: dict) -> float | None:
    if not isinstance(t, dict):
        return None
    if t.get("value") is not None:
        return float(t["value"])
    if t.get("start") is not None and t.get("end") is not None:
        return (float(t["start"]) + float(t["end"])) / 2
    return None


def _band(x: float, edges: list[float]) -> float:
    for i, e in enumerate(edges):
        if x < e:
            return float(i + 1)
    return float(len(edges) + 1)


HARD_WORDS = re.compile(r"all[- ]?out|\bmax\b|sprint|stride|\bhard\b|threshold|vo2|race pace", re.I)
EASY_WORDS = re.compile(r"easy|recover|walk|\bjog\b|\brest\b|cool|warm|spin", re.I)


def intensity(step: dict, ftp: float | None) -> float:
    """A zone-like 1-7 number for a planned step, from whichever target it has."""
    p, hr, pace = step.get("power"), step.get("hr"), step.get("pace")
    if isinstance(p, dict) and (v := _mid(p)) is not None:
        units = p.get("units")
        if units == "power_zone":
            return v
        pct = v if units == "%ftp" else (v / ftp * 100 if units == "w" and ftp else None)
        if pct is not None:
            return _band(pct, [56, 76, 88, 95, 106, 121, 151])
    if isinstance(hr, dict) and (v := _mid(hr)) is not None:
        units = hr.get("units")
        if units == "hr_zone":
            return v
        if units == "%lthr":
            return _band(v, [81, 90, 94, 100])
        if units in ("%hr", "%max_hr"):
            return _band(v, [68, 83, 87, 92])
    if isinstance(pace, dict) and (v := _mid(pace)) is not None:
        units = pace.get("units")
        if units == "pace_zone":
            return v
        if units == "%pace":
            return _band(v, [78, 88, 95, 100])
    text = step.get("text") or ""
    if HARD_WORDS.search(text):
        return 5.0
    if EASY_WORDS.search(text):
        return 1.0
    return 2.0


def level(step: dict, ftp: float | None) -> float:
    """A finer number than intensity() for matching steps on the clock: % FTP for a power step."""
    p = step.get("power")
    if isinstance(p, dict) and (v := _mid(p)) is not None:
        if p.get("units") == "%ftp":
            return v
        if p.get("units") == "w" and ftp:
            return v / ftp * 100
    return intensity(step, ftp) * 15


def _target(step: dict) -> str | None:
    for key, unit_names in (("power", {"%ftp": "% FTP", "w": " W", "power_zone": " (power zone)"}),
                            ("hr", {"hr_zone": " (HR zone)", "%lthr": "% LTHR", "%hr": "% max HR"}),
                            ("pace", {"pace_zone": " (pace zone)", "%pace": "% threshold pace"})):
        t = step.get(key)
        if isinstance(t, dict) and (t.get("value") is not None or t.get("start") is not None):
            v = t["value"] if t.get("value") is not None else f"{t['start']}-{t['end']}"
            u = t.get("units") or ""
            if u.endswith("zone"):
                return f"Z{v}{unit_names.get(u, '')}"
            return f"{v}{unit_names.get(u, ' ' + u)}"
    return None


def flatten(workout_doc: dict, ftp: float | None = None) -> list[dict] | None:
    """The workout's steps in order, repeats expanded: [{label, sec, kind, intensity, target}], or None
    when a step has no duration (distance steps can't be laid over time)."""
    out = []

    def walk(steps, parent_text=None):
        for s in steps or []:
            if s.get("steps"):
                for _ in range(int(s.get("reps") or 1)):
                    if not walk(s["steps"], s.get("text")):
                        return False
                continue
            sec = s.get("duration")
            if not sec:
                return False
            out.append({"label": s.get("text") or parent_text or "", "sec": int(sec),
                        "warmup": bool(s.get("warmup")), "cooldown": bool(s.get("cooldown")),
                        "intensity": intensity(s, ftp), "level": level(s, ftp), "target": _target(s),
                        "watts": level(s, ftp) * ftp / 100 if ftp and isinstance(s.get("power"), dict)
                        and (s["power"].get("units") in ("w", "%ftp")) else None})
        return True

    if not walk((workout_doc or {}).get("steps")):
        return None
    for i, s in enumerate(out):
        prev = out[i - 1]["intensity"] if i else 0
        nxt = out[i + 1]["intensity"] if i + 1 < len(out) else 0
        if s["warmup"] and s["intensity"] < WORK_INTENSITY:
            s["kind"] = "warmup"
        elif s["cooldown"]:
            s["kind"] = "cooldown"
        elif s["intensity"] >= WORK_INTENSITY or (s["intensity"] >= 3 and s["intensity"] >= max(prev, nxt) + 1):
            s["kind"] = "work"
        elif any(x["intensity"] >= WORK_INTENSITY for x in out[:i]) and any(x["intensity"] >= WORK_INTENSITY for x in out[i + 1:]):
            s["kind"] = "recovery"
        else:
            s["kind"] = "steady"
    return out


# --- the recording ---

def per_second(st: dict) -> dict:
    """The streams on a 1-second grid of elapsed time (pauses forward-filled; speed and power are 0
    while stopped)."""
    t = st.get("time") or []
    if not t:
        return {"n": 0}
    n = int(t[-1]) + 1
    out = {"n": n}
    for key in ("distance", "velocity_smooth", "heartrate", "watts", "cadence"):
        src = st.get(key) or []
        if not src or len(src) != len(t):
            continue
        arr = [0.0] * n
        j, last = 0, None
        stops = key in ("velocity_smooth", "watts", "cadence")
        for sec in range(n):
            while j < len(t) and t[j] <= sec:
                last = src[j]
                j += 1
            recorded = j > 0 and int(t[j - 1]) == sec
            v = last if (recorded or not stops) else 0.0
            arr[sec] = float(v) if v is not None else 0.0
        out[key] = arr
    return out


def effort_of(ps: dict, sport: str) -> tuple[list[float] | None, str]:
    """The effort signal: speed (run), power (ride), else heart rate."""
    main = "velocity_smooth" if sport == "run" else "watts"
    for key, name in ((main, "speed" if sport == "run" else "power"), ("heartrate", "heart rate")):
        x = ps.get(key)
        if x and sum(1 for v in x if v > 0) > len(x) * 0.3:
            return x, name
    return None, "none"


def smooth(x: list[float], w: int) -> list[float]:
    if w <= 1:
        return list(x)
    pref = [0.0]
    for v in x:
        pref.append(pref[-1] + v)
    h = w // 2
    n = len(x)
    return [(pref[min(n, i + h + 1)] - pref[max(0, i - h)]) / (min(n, i + h + 1) - max(0, i - h)) for i in range(n)]


def _pct(x: list[float], q: float) -> float:
    s = sorted(x)
    return s[min(len(s) - 1, max(0, int(q * (len(s) - 1))))] if s else 0.0


def _mean(x: list[float], a: int, b: int) -> float:
    seg = x[max(0, a):max(0, b)]
    return sum(seg) / len(seg) if seg else 0.0


# --- laying the plan over the effort ---

def align_code(steps: list[dict], eff: list[float], res: int = 5) -> list[tuple[int, int] | None]:
    """The work steps placed together (dynamic programming, 5-s grid): each gains for how far its
    effort stands above the session's easy level, times its length, and loses for a gap to the
    previous work step far from the plan's. So strides aren't placed inside the all-out effort that
    follows them."""
    n = len(eff)
    work = [i for i, s in enumerate(steps) if s["kind"] == "work"]
    if not work:
        return _fill(steps, {}, n)
    pref = [0.0]
    for v in eff:
        pref.append(pref[-1] + v)
    base, top = _pct(eff, 0.4), _pct(eff, 0.97)
    spread = (top - base) or 1.0

    def gain(t: int, d: int) -> float:   # weighted by length: four strides can't outweigh the 3 min they'd sit in
        return ((pref[min(n, t + d)] - pref[t]) / d - base) / spread * d

    gaps, prev = [], -1
    for i in work:
        gaps.append(sum(steps[j]["sec"] for j in range(prev + 1, i)))
        prev = i
    durs = [steps[i]["sec"] for i in work]
    tail = [sum(durs[k + 1:]) for k in range(len(work))]
    # layer k: {start: (total, previous start)}
    layers: list[dict[int, tuple[float, int | None]]] = []
    first = {}
    for t in range(int(gaps[0] * 0.4) // res * res, min(n - durs[0] - tail[0], int(gaps[0] * 2.2) + 600), res):
        pen = abs(t - gaps[0]) / (gaps[0] + 300) * max(durs[0], 60)
        first[t] = (gain(t, durs[0]) - 0.5 * pen, None)
    layers.append(first)
    for k in range(1, len(work)):
        g, d, cur = gaps[k], durs[k], {}
        prev_layer, d_prev = layers[-1], durs[k - 1]
        if not prev_layer:
            break
        for t0, (tot, _) in prev_layer.items():
            end0 = t0 + d_prev
            lo = end0 + int(g * 0.3)
            hi = min(n - d - tail[k], end0 + int(g * 2.2) + 120)
            for t in range(lo // res * res, hi + 1, res):
                if t < end0:
                    continue
                pen = abs((t - end0) - g) / (g + 60) * max(d, 60)
                v = tot + gain(t, d) - 0.5 * pen
                if t not in cur or v > cur[t][0]:
                    cur[t] = (v, t0)
        layers.append(cur)
    if len(layers) < len(work) or not layers[-1]:
        return _fill(steps, {}, n)
    t = max(layers[-1], key=lambda x: layers[-1][x][0])
    starts = [t]
    for k in range(len(work) - 1, 0, -1):
        t = layers[k][t][1]
        starts.append(t)
    starts.reverse()
    return _fill(steps, {i: (st, st + steps[i]["sec"]) for i, st in zip(work, starts)}, n)


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx, syy = sum((x - mx) ** 2 for x in xs), sum((y - my) ** 2 for y in ys)
    return sxy / (sxx * syy) ** 0.5 if sxx and syy else 0.0


def align_clock(steps: list[dict], eff: list[float], max_offset: int = 600) -> list[tuple[int, int] | None]:
    """The plan on the clock - right for a workout an indoor app ran step by step (ERG): the start
    offset where the steps' intensities best match the effort; steps past the end of the recording
    are not done, and in a run of work steps with no rest (a ramp to failure) the first one far
    below the one before marks where the athlete stopped."""
    n = len(eff)
    by_watts = all(st.get("watts") for st in steps)
    best = (-2.0, 0)
    for o in range(0, min(max_offset, n // 2) + 1, 5):
        xs, ys, pos, held = [], [], o, 0
        for st in steps:
            if pos + st["sec"] // 2 <= n:
                m = _mean(eff, pos, min(n, pos + st["sec"]))
                xs.append(st.get("level", st["intensity"]))
                ys.append(m)
                if by_watts:   # full marks on target, none 12% off it
                    held += st["sec"] * max(0.0, 1 - abs(m - st["watts"]) / (0.12 * st["watts"]))
            pos += st["sec"]
        # power targets: the seconds the planned watts were held (a ramp's failed steps don't pull
        # the whole plan off); otherwise how well the effort follows the plan's shape
        r = held + _pearson(xs, ys) if by_watts else _pearson(xs, ys)
        if r > best[0]:
            best = (r, o)
    segs: list[tuple[int, int] | None] = []
    pos = best[1]
    for st in steps:
        a, b = pos, min(n, pos + st["sec"])
        segs.append((a, b) if b - a >= max(5, st["sec"] // 2) else None)
        pos += st["sec"]
    for i in range(1, len(steps)):
        if steps[i]["kind"] != "work" or steps[i - 1]["kind"] != "work" or not segs[i] or not segs[i - 1]:
            continue
        if _mean(eff, *segs[i]) < 0.8 * _mean(eff, *segs[i - 1]):
            stop = segs[i][0]
            j = i
            while j < len(steps) and steps[j]["kind"] == "work":
                segs[j] = None
                j += 1
            if j < len(steps) and segs[j]:
                segs[j] = (stop, segs[j][1])
            break
    return segs


def _fill(steps: list[dict], found: dict[int, tuple[int, int]], n: int) -> list[tuple[int, int] | None]:
    """The steps between found work steps share each gap in proportion to their planned length."""
    out: list[tuple[int, int] | None] = [None] * len(steps)
    for i, se in found.items():
        out[i] = se
    anchors = sorted(found)
    bounds = [(-1, 0)] + [(i, found[i][1]) for i in anchors]
    for (a_i, a_end), b in zip(bounds, anchors + [len(steps)]):
        b_start = found[b][0] if b < len(steps) else n
        idx = [j for j in range(a_i + 1, b) if j not in found]
        if not idx:
            continue
        total = sum(steps[j]["sec"] for j in idx) or 1
        span = max(0, b_start - a_end)
        if b == len(steps):   # after the last work step: no stretching of the cool-down past the plan
            span = min(span, int(total * 1.5)) if found else span
        pos = a_end
        for j in idx:
            length = round(span * steps[j]["sec"] / total)
            out[j] = (pos, min(b_start, pos + length)) if length > 0 else None
            pos += length
    return out


def refine(steps: list[dict], segs: list, eff: list[float]) -> list:
    """Each work step's edges moved to where the effort really starts to rise (onset: 15% of the way
    from the level before to the level held) and starts to drop (20% down from the level held) -
    an all-out start's acceleration and its last seconds belong to the effort."""
    e = smooth(eff, 3)
    n = len(e)
    segs = list(segs)
    for i, s in enumerate(steps):
        if s["kind"] != "work" or not segs[i]:
            continue
        a, b = segs[i]
        d = b - a
        slack = max(8, min(40, d // 2))
        inner = _mean(e, a + d // 4, b - d // 4) if d >= 12 else _mean(e, a, b)
        pre = min(_mean(e, a - 40, a - 10), inner) if a >= 10 else _pct(e, 0.3)
        post = min(_mean(e, b + 10, b + 40), inner) if b + 10 < n else _pct(e, 0.3)
        if inner - pre <= 0 and inner - post <= 0:
            continue
        rise, drop = pre + 0.15 * (inner - pre), inner - 0.2 * (inner - post)
        lo_a, hi_a = max(1, a - slack), min(b - 4, a + slack)
        while a > lo_a and e[a - 1] >= rise:     # back to where the rise began ...
            a -= 1
        while a < hi_a and e[a] < rise:          # ... or forward to it
            a += 1
        lo_b, hi_b = max(a + 4, b - slack), min(n - 1, b + slack)
        while b < hi_b and e[b] >= drop:         # on to where the drop began ...
            b += 1
        while b > lo_b and e[b - 1] < drop:      # ... or back to it
            b -= 1
        segs[i] = (a, b)
    # neighbours touch the trimmed work steps
    for i in range(len(steps)):
        if steps[i]["kind"] == "work" or not segs[i]:
            continue
        a, b = segs[i]
        if i and segs[i - 1] and steps[i - 1]["kind"] == "work":
            a = segs[i - 1][1]
        if i + 1 < len(steps) and segs[i + 1] and steps[i + 1]["kind"] == "work":
            b = segs[i + 1][0]
        segs[i] = (a, b) if b > a else None
    return segs


def score(steps: list[dict], segs: list, eff: list[float]) -> float:
    """0-1: how clearly the work steps stand out from the 30 s around them, how many were found,
    and how close their lengths are to the plan."""
    work = [i for i, s in enumerate(steps) if s["kind"] == "work"]
    if not work:
        return 1.0 if any(segs) else 0.0
    spread = (_pct(eff, 0.97) - _pct(eff, 0.05)) or 1.0
    found = [i for i in work if segs[i]]
    if not found:
        return 0.0
    in_work = bytearray(len(eff))
    for i in found:
        in_work[segs[i][0]:segs[i][1]] = b"\x01" * (segs[i][1] - segs[i][0])
    contrast, fit = [], []
    for i in found:
        a, b = segs[i]
        # the 30 s around that aren't another work step (a ramp's steps follow each other)
        around = [eff[t] for t in list(range(max(0, a - 30), a)) + list(range(b, min(len(eff), b + 30)))
                  if not in_work[t]]
        c = (_mean(eff, a, b) - (sum(around) / len(around) if len(around) >= 10 else _pct(eff, 0.4))) / spread
        contrast.append(max(0.0, min(1.0, c * 2.5)))
        d, p = b - a, steps[i]["sec"]
        fit.append(min(d, p) / max(d, p) if d > 0 else 0)
    return round((sum(contrast) / len(contrast)) * (len(found) / len(work)) * (sum(fit) / len(fit)) ** 0.5, 3)


AI_PROMPT = """You lay a planned workout over what the athlete actually did, to find the real intervals.

The planned steps, in order (i, kind, planned duration in seconds, target, text):
{steps}

The recording, one line every {every} s: elapsed second, {effort_name}, heart rate (bpm).
{profile}

For every planned step, give the second where it really started and where it really ended, judging
by the effort ({effort_name} first, heart rate lags by 20-40 s) - not by laps or by the clock. The
athlete may have warmed up longer, cut a recovery short, paused, or not done a step (then null).
Steps keep their order and don't overlap. A work step starts where the effort rises and ends where it
drops. Answer with JSON only, no prose:
{{"steps": [{{"i": 0, "start": 0, "end": 900}}, {{"i": 1, "start": null, "end": null}}, ...]}}"""


def _profile(eff: list[float], hr: list[float] | None, every: int, effort_name: str) -> str:
    lines = []
    for t in range(0, len(eff), every):
        e = _mean(eff, t, t + every)
        h = _mean(hr, t, t + every) if hr else 0
        e_txt = f"{e:.2f}" if effort_name == "speed m/s" else f"{e:.0f}"
        lines.append(f"{t} {e_txt} {h:.0f}")
    return "\n".join(lines)


def align_ai(steps: list[dict], eff: list[float], hr: list[float] | None, effort_name: str) -> list | None:
    """Gemini (Claude if Gemini fails) lays the plan over a 10-s profile; None when it can't."""
    from core.api_log import trigger
    from core.llm import write_text
    every = max(AI_SECONDS_PER_LINE, math.ceil(len(eff) / AI_MAX_LINES))
    unit = {"speed": "speed m/s", "power": "power W", "heart rate": "heart rate bpm"}.get(effort_name, effort_name)
    step_lines = "\n".join(f"{i} {s['kind']} {s['sec']} {s.get('target') or '-'} {s['label'][:60]}"
                           for i, s in enumerate(steps))
    prompt = AI_PROMPT.format(steps=step_lines, every=every, effort_name=unit,
                              profile=_profile(eff, hr, every, unit))
    try:
        with trigger("session_analysis"):
            answer = write_text("session_aligner", prompt, 0, "Answer with the JSON only.")
    except Exception as e:
        logger.warning(f"AI alignment unavailable: {e}")
        return None
    return parse_ai(answer, len(steps), len(eff))


def parse_ai(answer, n_steps: int, n: int) -> list | None:
    """The model's JSON as [(start, end) | None] per step; None when it isn't usable."""
    if isinstance(answer, list):
        answer = "".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in answer)
    m = re.search(r"\{.*\}", answer or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    out: list = [None] * n_steps
    last = -1
    for item in data.get("steps") or []:
        try:
            i, a, b = int(item["i"]), item.get("start"), item.get("end")
        except (KeyError, TypeError, ValueError):
            return None
        if not (0 <= i < n_steps) or a is None or b is None:
            continue
        a, b = max(0, int(a)), min(n, int(b))
        if b <= a or a < last:
            return None
        out[i] = (a, b)
        last = b
    return out if any(out) else None


# --- sessions without a plan ---

def efforts(eff: list[float], effort_name: str) -> list[dict] | None:
    """The clear efforts of an unplanned session: sustained well above its easy level. None for a
    steady session or one too variable to call (hills, stop-and-go)."""
    e = smooth(eff, 15)
    moving = [v for v in e if v > 0]
    if len(moving) < 300:
        return None
    base, top = _pct(moving, 0.4), _pct(moving, 0.95)
    lift = (top - base) / base if base else 0
    if (effort_name == "heart rate" and top - base < 12) or (effort_name != "heart rate" and lift < 0.15):
        return None
    bar = base + 0.5 * (top - base)
    blocks, start = [], None
    for t, v in enumerate(e + [0.0]):
        if v >= bar and start is None:
            start = t
        elif v < bar and start is not None:
            blocks.append([start, t])
            start = None
    merged = []
    for b in blocks:
        if merged and b[0] - merged[-1][1] <= 10:
            merged[-1][1] = b[1]
        else:
            merged.append(b)
    merged = [b for b in merged if b[1] - b[0] >= EFFORT_MIN_SEC]
    if not merged or len(merged) > EFFORT_MAX_BLOCKS:
        return None
    out, pos = [], 0
    for a, b in merged:
        if a > pos:
            out.append({"kind": "steady" if not out else "recovery", "label": "", "sec": None, "seg": (pos, a)})
        out.append({"kind": "work", "label": "effort", "sec": None, "seg": (a, b)})
        pos = b
    if pos < len(eff):
        out.append({"kind": "steady", "label": "", "sec": None, "seg": (pos, len(eff))})
    return out


# --- numbers ---

def _np(w: list[float]) -> float | None:
    if len(w) < 60:
        return None
    r = smooth(w, 30)
    return (sum(v ** 4 for v in r) / len(r)) ** 0.25


def stats(ps: dict, a: int, b: int, sport: str) -> dict:
    out = {"start_sec": a, "end_sec": b, "duration_sec": b - a}
    dist = ps.get("distance")
    if dist:
        d = dist[min(b, len(dist) - 1)] - dist[a]
        out["distance_m"] = round(d, 1) if d > 0 else None
        if d > 0:
            out["speed_mps"] = round(d / (b - a), 3)
            if sport == "run":
                out["pace_sec_per_km"] = round((b - a) / d * 1000, 1)
    hr = [v for v in (ps.get("heartrate") or [])[a:b] if v > 0]
    if hr:
        out["avg_hr"], out["max_hr"] = round(sum(hr) / len(hr), 1), max(hr)
    w = (ps.get("watts") or [])[a:b]
    if w and any(w):
        out["avg_power_w"] = round(sum(w) / len(w), 1)
        if (np_ := _np(w)) is not None:
            out["np_w"] = round(np_, 1)
    cad = [v for v in (ps.get("cadence") or [])[a:b] if v > 0]
    if cad:
        c = sum(cad) / len(cad)
        out["avg_cadence"] = round(c * 2 if sport == "run" and c < 120 else c, 1)   # runs: steps per minute
    return out


def _out(row: dict, sport: str) -> float | None:
    return row.get("speed_mps") if sport == "run" else row.get("avg_power_w")


def session_metrics(ps: dict, rows: list[dict], sport: str) -> dict:
    """kJ, decoupling of the longest steady stretch only, and how the reps changed (first vs last)."""
    m: dict = {}
    w = ps.get("watts")
    work = [r for r in rows if r["kind"] == "work"]
    if w and any(w):
        m["kj_total"] = round(sum(w) / 1000, 1)
        if work:
            m["kj_before_work"] = round(sum(w[:work[0]["start_sec"]]) / 1000, 1)
    steady = [r for r in rows if r["kind"] in ("steady", "recovery") and r["duration_sec"] >= 1200]
    if not rows:
        steady = [{"start_sec": 0, "end_sec": ps["n"], "duration_sec": ps["n"]}]
    out_key = "velocity_smooth" if sport == "run" else "watts"
    hr, outp = ps.get("heartrate"), ps.get(out_key)
    if steady and hr and outp:
        s = max(steady, key=lambda r: r["duration_sec"])
        a, b = s["start_sec"], s["end_sec"]
        half = (a + b) // 2

        def ratio(x, y):
            pairs = [(o, h) for o, h in zip(outp[x:y], hr[x:y]) if o > 0 and h > 0]
            return (sum(o for o, _ in pairs) / sum(h for _, h in pairs)) if len(pairs) > 120 else None
        r1, r2 = ratio(a, half), ratio(half, b)
        if r1 and r2:
            m["steady_decoupling_pct"] = round((r1 - r2) / r1 * 100, 1)
            m["steady_stretch"] = f"{a // 60}-{b // 60} min"
    groups: dict = {}
    for r in work:
        groups.setdefault(r.get("planned_sec") or round(r["duration_sec"] / 30) * 30, []).append(r)
    reps = max((g for g in groups.values() if len(g) >= 2), key=len, default=None)
    if reps:
        first, last = reps[0], reps[-1]
        if first.get("avg_hr") and last.get("avg_hr"):
            m["work_hr_drift_bpm"] = round(last["avg_hr"] - first["avg_hr"], 1)
        o1, o2 = _out(first, sport), _out(last, sport)
        if o1 and o2:
            m["work_fade_pct"] = round((o2 - o1) / o1 * 100, 1)
        m["reps_compared"] = f"{len(reps)} x {first.get('planned_sec') or first['duration_sec']} s"
    return m


# --- one session ---

def load_activity(external_id: str) -> dict | None:
    rows = query("""SELECT external_id, name, type, start_time, ftp_at_time, raw_payload, moving_time_sec
                    FROM activities WHERE external_id = %s;""", (external_id,))
    return rows[0] if rows else None


def analyze(external_id: str, use_ai: bool = True, streams: dict | None = None, event: dict | None = None,
            store_result: bool = True) -> dict:
    """Finds the session's real intervals and stores them, with the planned workout and the in-session
    numbers; reads a fitness test from them. Returns {method, score, intervals, metrics, plan}."""
    a = load_activity(external_id)
    if not a:
        raise ValueError(f"No activity {external_id}")
    sport = _sport(a["type"])
    result = {"external_id": external_id, "method": "none", "score": None, "intervals": [], "metrics": {},
              "plan": None, "note": None}
    ev = event if event is not None else (find_event(a) if sport else None)
    steps = flatten(ev.get("workout_doc"), a.get("ftp_at_time")) if ev else None
    if ev:
        result["plan"] = {"event_id": ev.get("id"), "name": ev.get("name"), "load": ev.get("icu_training_load"),
                          "moving_time_sec": ev.get("moving_time"), "steps": steps}
    if not sport:
        result["note"] = "not a ride or run"
        if store_result:
            _store(a, result)
        return result
    ps = per_second(streams if streams is not None else fetch_streams(external_id))
    eff, effort_name = effort_of(ps, sport) if ps.get("n") else (None, "none")
    if not eff:
        result["note"] = "no speed, power or heart rate recorded"
        if store_result:
            _store(a, result)
        return result

    rows = []
    if steps and any(s["kind"] == "work" for s in steps):
        candidates = [("plan+code", refine(steps, align_code(steps, eff), eff)),
                      ("plan+clock", align_clock(steps, eff))]
        if use_ai and max(score(steps, s, eff) for _, s in candidates) < AI_BELOW:   # code didn't find it well
            ai = align_ai(steps, eff, ps.get("heartrate"), effort_name)
            if ai:
                candidates.append(("plan+ai", refine(steps, ai, eff)))
        scored = sorted(((score(steps, s, eff), m, s) for m, s in candidates), key=lambda x: -x[0])
        best_score, method, segs = scored[0]
        result.update(method=method, score=best_score,
                      note=", ".join(f"{m} {sc:.2f}" for sc, m, _ in scored))
        if best_score >= MIN_SCORE:
            for i, (s, seg) in enumerate(zip(steps, segs)):
                if seg and seg[1] > seg[0]:
                    rows.append({"kind": s["kind"], "label": s["label"], "planned_sec": s["sec"], "target": s["target"],
                                 **stats(ps, seg[0], seg[1], sport)})
        else:
            result["note"] = (f"the planned efforts aren't in the recording - not done, or done differently "
                              f"({result['note']})")
            result["method"] = "plan-unmatched"
    else:
        found = efforts(eff, effort_name)
        if found:
            result["method"] = "efforts"
            for f in found:
                rows.append({"kind": f["kind"], "label": f["label"], "planned_sec": None, "target": None,
                             **stats(ps, f["seg"][0], f["seg"][1], sport)})
        else:
            result["note"] = "steady session: no separate efforts"
    result["intervals"] = rows
    result["effort_signal"] = effort_name
    result["metrics"] = session_metrics(ps, rows, sport)
    if store_result:
        _store(a, result)
        try:
            from core import fitness_tests
            fitness_tests.read(a, result, ps)
        except Exception as e:
            logger.warning(f"Fitness test of {external_id} not read: {e}", exc_info=True)
    return result


def _store(a: dict, r: dict):
    m, plan = r["metrics"], r["plan"] or {}
    raw = a.get("raw_payload") or {}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE activities SET planned_event_id = %s, planned_name = %s, planned_load = %s,
                               planned_moving_time_sec = %s, planned_steps = %s, compliance_pct = %s
                           WHERE external_id = %s;""",
                        (plan.get("event_id"), plan.get("name"), plan.get("load"), plan.get("moving_time_sec"),
                         json.dumps(plan.get("steps")) if plan.get("steps") else None, raw.get("compliance"),
                         a["external_id"]))
            cur.execute("DELETE FROM activity_intervals WHERE external_id = %s;", (a["external_id"],))
            for i, row in enumerate(r["intervals"]):
                cur.execute("""INSERT INTO activity_intervals (external_id, idx, kind, label, planned_sec, target,
                                   start_sec, end_sec, duration_sec, distance_m, speed_mps, pace_sec_per_km, avg_hr,
                                   max_hr, avg_power_w, np_w, avg_cadence)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s);""",
                            (a["external_id"], i, row["kind"], row.get("label"), row.get("planned_sec"), row.get("target"),
                             row["start_sec"], row["end_sec"], row["duration_sec"], row.get("distance_m"),
                             row.get("speed_mps"), row.get("pace_sec_per_km"), row.get("avg_hr"), row.get("max_hr"),
                             row.get("avg_power_w"), row.get("np_w"), row.get("avg_cadence")))
            work = [x for x in r["intervals"] if x["kind"] == "work"]
            planned_work = sum(1 for s in (plan.get("steps") or []) if s["kind"] == "work") or None
            cur.execute("""INSERT INTO activity_analysis (external_id, analyzed_at, method, plan_source, work_found,
                               work_planned, score, note, kj_total, kj_before_work, steady_decoupling_pct,
                               work_hr_drift_bpm, work_fade_pct, metrics)
                           VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (external_id) DO UPDATE SET analyzed_at = now(), method = EXCLUDED.method,
                               plan_source = EXCLUDED.plan_source, work_found = EXCLUDED.work_found,
                               work_planned = EXCLUDED.work_planned, score = EXCLUDED.score, note = EXCLUDED.note,
                               kj_total = EXCLUDED.kj_total, kj_before_work = EXCLUDED.kj_before_work,
                               steady_decoupling_pct = EXCLUDED.steady_decoupling_pct,
                               work_hr_drift_bpm = EXCLUDED.work_hr_drift_bpm, work_fade_pct = EXCLUDED.work_fade_pct,
                               metrics = EXCLUDED.metrics;""",
                        (a["external_id"], r["method"], "intervals_event" if plan else "none", len(work), planned_work,
                         r["score"], r["note"], m.get("kj_total"), m.get("kj_before_work"),
                         m.get("steady_decoupling_pct"), m.get("work_hr_drift_bpm"), m.get("work_fade_pct"),
                         json.dumps({**m, "effort_signal": r.get("effort_signal"), "version": METHOD_VERSION})))
        conn.commit()
    finally:
        conn.close()


# --- runs ---

def pending(days: int, now: datetime | None = None, settle_min: int = SETTLE_MIN) -> list[str]:
    """Rides and runs of the last `days` without an analysis, imported at least `settle_min` ago
    (Intervals.icu has paired them with the planned workout)."""
    now = now or datetime.now(timezone.utc)
    rows = query("""
        SELECT a.external_id FROM activities a
        WHERE a.superseded_by IS NULL AND a.type = ANY(%s) AND a.start_time >= %s
          AND a.created_at <= %s AND COALESCE(a.moving_time_sec, 0) >= 300
          AND NOT EXISTS (SELECT 1 FROM activity_analysis x WHERE x.external_id = a.external_id)
        ORDER BY a.start_time;
    """, (list(RIDE_TYPES | RUN_TYPES), now - timedelta(days=days), now - timedelta(minutes=settle_min)))
    return [r["external_id"] for r in rows]


def sync(days: int = 3, limit: int = 6, use_ai: bool = True) -> list[str]:
    """Analyses the new sessions (after every data sync). Returns their ids."""
    done = []
    for external_id in pending(days)[:limit]:
        try:
            analyze(external_id, use_ai=use_ai)
            done.append(external_id)
        except Exception as e:
            logger.warning(f"Session analysis of {external_id} failed: {e}", exc_info=True)
    return done


def stored(external_id: str) -> dict | None:
    """The stored analysis and intervals, or None."""
    rows = query("SELECT * FROM activity_analysis WHERE external_id = %s;", (external_id,))
    if not rows:
        return None
    iv = query("SELECT * FROM activity_intervals WHERE external_id = %s ORDER BY idx;", (external_id,))
    return {**rows[0], "intervals": iv}


def backfill(since: date, use_ai: bool = True, limit: int | None = None, redo: bool = False) -> int:
    """Every ride and run since `since` without an analysis (all of them with `redo`), newest first
    (scripts/backfill_sessions.py). Gemini is asked only where there is a planned workout."""
    rows = query(f"""
        SELECT a.external_id FROM activities a
        WHERE a.superseded_by IS NULL AND a.type = ANY(%s) AND a.start_time >= %s
          AND COALESCE(a.moving_time_sec, 0) >= 300
          {"" if redo else "AND NOT EXISTS (SELECT 1 FROM activity_analysis x WHERE x.external_id = a.external_id)"}
        ORDER BY a.start_time DESC;
    """, (list(RIDE_TYPES | RUN_TYPES), since))
    n = 0
    for i, r in enumerate(rows[:limit] if limit else rows):
        try:
            res = analyze(r["external_id"], use_ai=use_ai)
            n += 1
            if i % 25 == 0:
                logger.info(f"{i + 1}/{len(rows)}: {r['external_id']} {res['method']} ({len(res['intervals'])} intervals)")
        except Exception as e:
            logger.warning(f"Backfill analysis of {r['external_id']} failed: {e}")
    return n
