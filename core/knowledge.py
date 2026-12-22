"""
The dashboard's Knowledge page: the technical ideas the coach trains with (FTP, sweet spot, heart-rate
drift, W', durability, polarisation...) - what each is, what professional coaches look at in it and
how to read it - each with the athlete's own number and trend, computed here from the data already
synced (activities, their Intervals.icu payload, the per-session analysis, daily metrics, the nightly
progress report and thresholds). No LLM, no network: every number is code.

Also the "pro numbers" of one activity (for_activity), shown on the Last workout card, each linked to
its topic here.

A topic's own number: {value, sub, status (good / ok / watch / None), verdict, trend: [[day, v]],
trend_label}; None when there isn't enough data yet (the page says so). One topic failing never
breaks the page (logged, shown without a number).
"""
import logging
import re
import statistics
from datetime import date, datetime, timedelta

from core.overview import query

logger = logging.getLogger("AI_COACH_V1.knowledge")

GROUPS = [
    ("load", "Fitness & load"),
    ("power", "Power"),
    ("heart", "Heart rate & efficiency"),
    ("durability", "Durability & fuelling"),
    ("run", "Running"),
    ("recovery", "Recovery"),
]

# id: (group, title, what it is, what the pros look at, how to read it)
TOPICS = {
    "ftp": ("power", "FTP (functional threshold power)",
            "The highest power you can hold for roughly an hour - in practice from a ramp or 20-min test, or "
            "estimated from hard rides (eFTP). Every power zone and workout target is a % of it.",
            "Pros care less about FTP itself than about W/kg (it decides climbs) and whether eFTP from real rides "
            "agrees with the tested number. FTP is a training anchor, not a score.",
            "Your plan trains with the tested FTP for 8 weeks, then eFTP. eFTP well above it: a test will "
            "probably show more. W/kg: ~3 is a fit amateur, 4+ strong amateur racer, 5.5-6.5 World Tour."),
    "load": ("load", "Fitness, fatigue and form (CTL / ATL / TSB)",
             "CTL is your 6-week average daily training load (fitness), ATL the 1-week average (fatigue). "
             "Form (TSB) = fitness - fatigue.",
             "Pros plan CTL in blocks and time a positive form for races; in training weeks form is negative on "
             "purpose. The number is only as good as the load (TSS) behind it.",
             "Form above +5: fresh. -10 to +5: neutral. -10 to -30: productive training. Below -30 for days: "
             "overreaching - recovery needed."),
    "ramp": ("load", "Ramp rate",
             "How fast fitness (CTL) rises: CTL points gained per week.",
             "Coaches watch it to dose a build: a high ramp for a week or two is fine, for longer it is where "
             "illness and injuries come from.",
             "Up to ~5/week: steady. 5-8: a strong build. Above 8: aggressive. Above 12: very fast."),
    "monotony": ("load", "Training monotony and strain (Foster)",
                 "Monotony = the week's average daily load / its standard deviation (rest days count as 0). "
                 "Strain = weekly load x monotony.",
                 "Carl Foster linked monotony above 2.0 together with high strain to illness and overtraining. "
                 "Pros keep contrast: hard days hard, easy days really easy.",
                 "Under 1.5: good contrast. 1.5-2.0: getting samey. Over 2.0: every day alike - add real easy days."),
    "tss": ("load", "TSS, NP, IF and VI",
            "Normalised Power (NP) is the power your body 'felt' (surges weigh more). Intensity Factor IF = NP / "
            "FTP. TSS = hours x IF^2 x 100 (1 hour at FTP = 100). Variability Index VI = NP / average power.",
            "Pros read IF to check a ride was what it was meant to be (an endurance ride at IF 0.85 isn't one), "
            "and VI for pacing: time trials are ridden at VI ~1.02.",
            "IF: <0.75 endurance, 0.75-0.85 tempo, 0.85-0.95 sweet spot/threshold work, ~1.0 an hour race. "
            "VI <=1.05 steady, >1.10 surgy (group ride, hills)."),
    "sweet_spot": ("power", "Sweet spot",
                   "88-94% of FTP: hard enough to build threshold, easy enough to repeat often (2x20, 3x15...).",
                   "Pros use it in base and build phases for time-efficient threshold work, but don't live there - "
                   "too much of it is the 'grey zone' a polarised plan avoids.",
                   "A typical build week has 40-90 min of sweet spot. More than that week after week, with little "
                   "really easy riding, flattens progress."),
    "cp_wprime": ("power", "Critical power and W' (W-prime)",
                  "Critical power (CP) is the boundary between efforts you can sustain and those you can't (close to "
                  "FTP). W' is the fixed amount of work above CP you have - your 'matchbox', in kJ. Pmax is your peak "
                  "sprint power.",
                  "Pros (and race tactics) think in W': attacks, short climbs and sprints spend it, riding below CP "
                  "refills it. Two riders with the same FTP differ hugely in W'.",
                  "W' of 15-20 kJ is typical, 20-25 kJ punchy, over 25 kJ a sprinter/puncheur."),
    "wbal": ("power", "W' balance - how deep the matches burn",
             "W' balance tracks how much of your W' is left during a ride; the deepest dip shows how hard the "
             "hardest part really was.",
             "Coaches check that VO2max and anaerobic sessions actually drain W' (70-100%) - if they never get "
             "below half, the hard days weren't hard. Endurance days should barely touch it.",
             "Hard interval days: 70-100% used. Sweet spot and tempo: little (they're at or below CP). Endurance: ~0."),
    "power_curve": ("power", "Power curve (power profile)",
                    "Your best power for every duration - 5 s, 1 min, 5 min, 20 min... In W/kg it is your rider "
                    "profile.",
                    "Pros profile riders from it: sprinter (strong 5 s / 1 min), puncheur (5 min), time trialist / "
                    "climber (20-60 min) - and train the gaps or race to the strengths.",
                    "Watch the shape over time: a rising 20-min line with a flat 5-s one is a threshold build working."),
    "pedalling": ("power", "Cadence and left/right balance",
                  "Cadence is pedal revolutions per minute. L/R balance is the share of power from each leg (dual-"
                  "sided power meters).",
                  "Pros self-select ~85-100 rpm on the flat. A balance that drifts away from 50/50 as you tire, or "
                  "suddenly changes, is checked as a fit, strength or injury signal.",
                  "Within 48/52 is normal. A shift of 3+ points from your usual is worth a look."),
    "decoupling": ("heart", "Heart-rate drift (aerobic decoupling, Pw:HR / Pa:HR)",
                   "On a steady session: how much heart rate rises compared with power (or pace) from the first half "
                   "to the second.",
                   "Joe Friel's base-fitness test: when a long steady ride or run stays under ~5% drift, the aerobic "
                   "base is there. Pros also read it for heat, hydration and fuelling.",
                   "Under 5%: aerobically fit for that duration. 5-8%: getting there. Over 8%: fading (or heat, "
                   "dehydration, under-fuelling). Negative: often a cold start or cooling down outside."),
    "ef": ("heart", "Efficiency factor (EF) and power per heartbeat",
           "EF = NP / average heart rate on a steady ride: watts per beat. Intervals.icu also gives power/HR for "
           "the time in Zone 2 only.",
           "One of the clearest signs of aerobic progress: the same heart rate producing more power, week after "
           "week. Pros compare like with like (same type of ride, similar conditions).",
           "Absolute numbers depend on you; the trend counts. A few % up over 6-8 weeks of base is real progress."),
    "interval_fade": ("heart", "Interval fade and heart-rate creep",
                      "Within an interval session: how much the last reps lose in power or pace against the first "
                      "(fade), and how much heart rate rises for the same work (creep).",
                      "Coaches use it to judge whether a session was dosed right: a little creep is normal, a big "
                      "fade means the targets were too high or the recovery too short.",
                      "Fade within 3%: well paced. 3-8%: hard but OK. Over 8%: overcooked. HR creep under ~5 bpm "
                      "rep-to-rep is normal."),
    "lt1": ("heart", "LT1 from heart-rate variability (DFA alpha 1)",
            "LT1 is the first lactate threshold - the top of 'easy'. DFA alpha 1 is a measure of beat-to-beat "
            "heart-rate patterns that crosses 0.75 near LT1, so a chest strap can find it without a lab.",
            "Endurance pros train most of their hours below LT1. Finding it from the strap, ride after ride, sets "
            "Zone 2 by your physiology instead of a % of FTP.",
            "Needs a chest strap that records RR intervals (wrist HR is not enough) and steady stretches on both "
            "sides of the threshold."),
    "polarisation": ("heart", "Intensity distribution (80/20, polarisation)",
                     "How your training time splits across three zones: below LT1 (easy), between the thresholds "
                     "(moderate, the 'grey zone') and above LT2 (hard).",
                     "Stephen Seiler's work on elite endurance athletes: ~80% easy, little moderate, ~10-20% hard. "
                     "Amateurs tend to ride too much in the middle.",
                     "75%+ easy with under ~15% moderate is a polarised or pyramidal week. 25%+ moderate: too grey."),
    "durability": ("durability", "Durability (fatigue resistance)",
                   "How much power you keep after you are already tired - the best 20 min after 15 kJ per kg of "
                   "work (~1,100 kJ for you), as a share of FTP.",
                   "The hottest topic in pro cycling physiology: races are won by who still has their numbers after "
                   "3-4 hours. World Tour riders lose under ~5% after 2,000-3,000 kJ.",
                   "95%+ of FTP after the work: durable. 90-95%: OK. Under 90%: fading - long rides and late "
                   "efforts in them build it."),
    "fuel": ("durability", "Carbohydrate burn and fuelling",
             "Intervals.icu estimates the carbohydrate a ride burned from its power. Per hour, it shows how much "
             "fuel the session asked for.",
             "Pros now eat 90-120 g of carbs an hour in races (a trained gut), and 60-90 g/h on long training rides. "
             "Under-fuelling shows as HR drift and lost late power.",
             "Burn above ~60 g/h: eat during the ride. Long rides are where the gut is trained for more."),
    "cs": ("run", "Critical speed (CS) and D'",
           "The running version of critical power: the fastest pace you can sustain for a long time (between "
           "half-marathon and 10 km pace for most), and D' - the distance you can run faster than that.",
           "Coaches set threshold and interval paces from CS rather than from race times, and retest it every "
           "few months.",
           "Threshold runs sit just under CS, VO2max reps clearly above it. D' of 150-300 m is typical."),
    "run_economy": ("run", "Running economy (metres per heartbeat)",
                    "On easy runs: how far you travel per heartbeat (grade-adjusted pace / heart rate). A practical "
                    "stand-in for running economy without a lab.",
                    "Pros measure economy as oxygen cost at a set pace; the field version is the same idea - more "
                    "speed for the same heart rate as the aerobic system and the legs adapt.",
                    "Compare easy runs with easy runs: rising = getting fitter or more economical."),
    "run_form": ("run", "Cadence, step length and grade-adjusted pace",
                 "Cadence is steps per minute; step length how far each step goes. Grade-adjusted pace (GAP) is "
                 "the flat-ground pace equal to your effort on hills.",
                 "Coaches look at changes rather than one 'right' cadence (180 is a myth as a rule): a rising "
                 "cadence at the same pace often means less overstriding and load per step.",
                 "Typical easy-running cadence: 160-180 spm. A sudden drop or a lopsided stride can signal fatigue "
                 "or a niggle."),
    "hrv": ("recovery", "Heart-rate variability (HRV)",
            "The variation in time between heartbeats overnight (rMSSD, in ms). Higher than your normal usually "
            "means recovered; a falling trend, accumulated stress.",
            "Pros read HRV against their own baseline - never against someone else's number - and over a week "
            "rather than one night.",
            "The 7-day average inside your normal range: fine. Below it for days: fatigue, illness or life stress "
            "- the plan lightens."),
    "rhr": ("recovery", "Resting heart rate and breathing rate",
            "Your lowest heart rate at rest, and your breathing rate overnight.",
            "Coaches watch for a rise against the 7-day average: +5 bpm or more, or breathing rate up, is an early "
            "sign of illness or overreaching, often a day before you feel it.",
            "Within ~3 bpm of your 7-day average: normal. +5 bpm or more: take it easy and watch for illness."),
}

RIDE = ("Ride", "VirtualRide", "GravelRide", "MountainBikeRide")
RUN = ("Run", "TrailRun", "VirtualRun")


# --- data ---

def _tz() -> str:
    from core.schedule import TZ
    return str(TZ)


def _activities(days: int = 180) -> list[dict]:
    return query("""
        SELECT a.external_id, a.name, a.type, (a.start_time AT TIME ZONE %s)::date AS day, a.moving_time_sec,
               a.avg_power_w, a.normalized_power_w, a.intensity_factor, a.variability_index, a.efficiency_factor,
               a.decoupling_pct, a.avg_hr, a.avg_cadence, a.avg_lr_balance, a.training_load, a.distance_m,
               a.average_speed_mps,
               (a.raw_payload->>'icu_rolling_ftp')::float AS eftp,
               (a.raw_payload->>'icu_rolling_w_prime')::float AS w_prime,
               (a.raw_payload->>'icu_max_wbal_depletion')::float AS wbal_depletion,
               (a.raw_payload->>'carbs_used')::float AS carbs,
               (a.raw_payload->>'gap')::float AS gap,
               (a.raw_payload->>'average_stride')::float AS stride,
               a.raw_payload->'icu_zone_times' AS zones, a.raw_payload->'icu_hr_zone_times' AS hr_zones,
               x.steady_decoupling_pct, x.work_fade_pct, x.work_hr_drift_bpm, x.kj_before_work, x.work_found
        FROM activities a LEFT JOIN activity_analysis x USING (external_id)
        WHERE a.superseded_by IS NULL AND a.start_time > now() - make_interval(days => %s)
        ORDER BY a.start_time;""", (_tz(), days))


def _profile() -> dict:
    from core.db import get_connection
    from core.metrics import load_athlete_profile
    conn = get_connection()
    try:
        return load_athlete_profile(conn)
    finally:
        conn.close()


def _daily(days: int = 120) -> list[dict]:
    return query("""SELECT day, ctl, atl, ramp_rate, hrv, hrv_weekly_avg, hrv_baseline_low, hrv_baseline_high,
                           hrv_status, resting_hr, resting_hr_7d_avg, sleep_respiration
                    FROM daily_metrics WHERE day > CURRENT_DATE - %s ORDER BY day;""", (days,))


def _f(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _median(xs) -> float | None:
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _iso(d) -> str:
    return d.isoformat() if isinstance(d, (date, datetime)) else str(d)


def _series(rows, key, ndigits=1, transform=None) -> list:
    out = []
    for r in rows:
        v = _f(r.get(key)) if isinstance(key, str) else key(r)
        if v is not None:
            out.append([_iso(r["day"]), round(transform(v) if transform else v, ndigits)])
    return out


def _dmy(d) -> str:
    d = d if isinstance(d, date) else date.fromisoformat(str(d)[:10])
    return f"{d.day}.{d.month}."


def _name(n: str | None) -> str:
    """'TrainingPeaks Virtual - Workout: FTP ramp (AI coach)' -> 'FTP ramp'."""
    n = re.sub(r"^.*?-\s*Workout:\s*", "", n or "", flags=re.I)
    return re.sub(r"\s*\(AI coach\)\s*$", "", n).strip()[:40]


def _pace(mps: float) -> str:
    s = round(1000 / mps)
    return f"{s // 60}:{s % 60:02d} /km"


def _rides(acts):
    return [a for a in acts if a["type"] in RIDE]


def _runs(acts):
    return [a for a in acts if a["type"] in RUN]


def _steady_ride(a) -> bool:
    from core.durability import is_steady
    return bool(a["normalized_power_w"]) and is_steady((a["moving_time_sec"] or 0) / 60,
                                                       _f(a["variability_index"]), _f(a["intensity_factor"]))


def _daily_loads(acts, start: date, end: date) -> list[float]:
    by = {}
    for a in acts:
        by[a["day"]] = by.get(a["day"], 0.0) + (_f(a["training_load"]) or 0.0)
    return [by.get(start + timedelta(days=i), 0.0) for i in range((end - start).days + 1)]


def _monotony(loads: list[float]) -> float | None:
    if sum(loads) <= 0:
        return None
    sd = statistics.pstdev(loads)
    return statistics.fmean(loads) / sd if sd > 0 else None


def _windows():
    from core import progress
    rep = progress.report() or {}
    return list(reversed(rep.get("windows") or [])), rep   # oldest first


# --- the athlete's own number per topic ---

def _ftp(c):
    p = c["profile"]
    ftp, w, eftp = _f(p.get("ftp")), _f(p.get("weight_kg")), _f(p.get("eftp"))
    if not ftp:
        return None
    src = (f"tested/set {_dmy(p['ftp_updated'])}" if p.get("ftp_source") == "set" and p.get("ftp_updated")
           else "from eFTP" if p.get("ftp_source") != "set" else "set")
    sub = " · ".join(x for x in (w and f"{ftp / w:.2f} W/kg", src, eftp and f"eFTP {eftp:.0f} W") if x)
    verdict = None
    if eftp and eftp > ftp * 1.03:
        verdict = "eFTP from your rides is above the training FTP - a test would probably show more."
    elif eftp and eftp < ftp * 0.95:
        verdict = "eFTP from your rides is clearly below the training FTP - hard rides lately were short of it."
    rides = [a for a in _rides(c["acts"]) if a["eftp"]]
    return {"value": f"{ftp:.0f} W", "sub": sub, "verdict": verdict, "trend": _series(rides, "eftp", 0),
            "trend_label": "eFTP after each ride (W)"}


def _load(c):
    d = [r for r in c["daily"] if r["ctl"] is not None and r["atl"] is not None]
    if not d:
        return None
    ctl, atl = float(d[-1]["ctl"]), float(d[-1]["atl"])
    tsb = ctl - atl
    if tsb > 5:
        status, v = "good", "fresh"
    elif tsb >= -10:
        status, v = "good", "neutral"
    elif tsb >= -30:
        status, v = "ok", "productive training fatigue"
    else:
        status, v = "watch", "deep fatigue - recovery needed soon"
    return {"value": f"{ctl:.0f} / {atl:.0f} / {tsb:+.0f}", "sub": "fitness / fatigue / form", "status": status,
            "verdict": f"Form {tsb:+.0f}: {v}.", "trend": _series(d, "ctl", 1), "trend_label": "Fitness (CTL)"}


def _ramp(c):
    d = [r for r in c["daily"] if r["ramp_rate"] is not None]
    if not d:
        return None
    r = float(d[-1]["ramp_rate"])
    status, v = (("good", "steady") if r <= 5 else ("ok", "a strong build") if r <= 8 else
                 ("watch", "aggressive") if r <= 12 else ("watch", "very fast"))
    return {"value": f"{r:+.1f} /week", "sub": "CTL points per week", "status": status,
            "verdict": f"{v[0].upper() + v[1:]}.", "trend": _series(d[::7] + ([d[-1]] if (len(d) - 1) % 7 else []),
                                                                   "ramp_rate", 1),
            "trend_label": "Ramp rate, weekly"}


def _monotony_topic(c):
    today = c["today"]
    m = _monotony(_daily_loads(c["acts"], today - timedelta(days=6), today))
    if m is None:
        return None
    week = sum(_daily_loads(c["acts"], today - timedelta(days=6), today))
    trend = []
    for i in range(11, -1, -1):
        end = today - timedelta(days=7 * i)
        mi = _monotony(_daily_loads(c["acts"], end - timedelta(days=6), end))
        if mi is not None:
            trend.append([end.isoformat(), round(mi, 2)])
    status = "good" if m < 1.5 else "ok" if m <= 2.0 else "watch"
    return {"value": f"{m:.1f}", "sub": f"strain {week * m:.0f} (7-day load {week:.0f})", "status": status,
            "verdict": {"good": "Good contrast between hard and easy days.",
                        "ok": "Days are getting similar - keep the easy days easy.",
                        "watch": "Every day looks alike - real easy or rest days add the contrast."}[status],
            "trend": trend, "trend_label": "7-day monotony, weekly"}


def _tss(c):
    rides = [a for a in _rides(c["acts"]) if a["normalized_power_w"] and a["intensity_factor"]]
    if not rides:
        return None
    a = rides[-1]
    np_, if_, vi = _f(a["normalized_power_w"]), _f(a["intensity_factor"]), _f(a["variability_index"])
    if_ = if_ / 100 if if_ and if_ > 2 else if_
    today = c["today"]
    trend = []
    for i in range(11, -1, -1):
        end = today - timedelta(days=7 * i)
        trend.append([end.isoformat(), round(sum(_daily_loads(c["acts"], end - timedelta(days=6), end)))])
    sub = " · ".join(x for x in (f"IF {if_:.2f}" if if_ else None, vi and f"VI {vi:.2f}",
                                 a["training_load"] and f"TSS {float(a['training_load']):.0f}") if x)
    verdict = None
    if vi:
        verdict = ("Steady pacing (VI ≤ 1.05)." if vi <= 1.05 else "Some surges (VI 1.05-1.10)." if vi <= 1.10
                   else "A surgy ride (VI over 1.10).")
    return {"value": f"NP {np_:.0f} W", "sub": f"{sub} - last ride, {_dmy(a['day'])}", "verdict": verdict,
            "trend": trend, "trend_label": "Training load (TSS) per 7 days"}


def _zone_secs(a, zid) -> float:
    for z in a.get("zones") or []:
        if isinstance(z, dict) and z.get("id") == zid:
            return float(z.get("secs") or 0)
    return 0.0


def _sweet_spot(c):
    ftp = _f(c["profile"].get("ftp"))
    if not ftp:
        return None
    today = c["today"]
    rides = _rides(c["acts"])
    trend = []
    for i in range(11, -1, -1):
        end = today - timedelta(days=7 * i)
        secs = sum(_zone_secs(a, "SS") for a in rides if end - timedelta(days=6) <= a["day"] <= end)
        trend.append([end.isoformat(), round(secs / 60)])
    four = sum(x[1] for x in trend[-4:])
    return {"value": f"{ftp * 0.88:.0f}-{ftp * 0.94:.0f} W", "sub": f"{four} min in the last 4 weeks "
            f"({four / 4:.0f} min/week)", "trend": trend, "trend_label": "Minutes in sweet spot per week",
            "verdict": ("Plenty of sweet spot - make sure the easy rides stay easy." if four / 4 > 90 else None)}


def _cp(c):
    p = c["profile"]
    wp, pmax, eftp = _f(p.get("w_prime_j")), _f(p.get("p_max_w")), _f(p.get("eftp"))
    if not wp:
        return None
    kind = "a sprinter/puncheur's" if wp > 25000 else "a punchy" if wp > 20000 else "a typical" if wp >= 15000 \
        else "a small"
    rides = [a for a in _rides(c["acts"]) if a["w_prime"]]
    return {"value": f"W' {wp / 1000:.1f} kJ",
            "sub": " · ".join(x for x in (eftp and f"CP ≈ eFTP {eftp:.0f} W", pmax and f"Pmax {pmax:.0f} W") if x),
            "verdict": f"{kind[0].upper() + kind[1:]} W'.", "trend": _series(rides, "w_prime", 1, lambda v: v / 1000),
            "trend_label": "W' after each ride (kJ)"}


def _wbal(c):
    wp = _f(c["profile"].get("w_prime_j"))
    rides = [a for a in _rides(c["acts"]) if a["wbal_depletion"] and a["day"] >= c["today"] - timedelta(days=90)]
    if not wp or not rides:
        return None
    pct = lambda a: min(100.0, 100 * float(a["wbal_depletion"]) / wp)
    recent = [a for a in rides if a["day"] >= c["today"] - timedelta(days=28)]
    if not recent:
        return None
    top = max(recent, key=pct)
    return {"value": f"{pct(top):.0f}%", "sub": f"deepest dip in 4 weeks: {_dmy(top['day'])}, "
            f"{_name(top['name'])}",
            "verdict": ("The hardest session really drained W'." if pct(top) >= 70 else
                        "The hardest session went fairly deep." if pct(top) >= 40 else
                        "No session in 4 weeks went deep into W' - fine in a base phase, short of a VO2max block."),
            "status": "good" if pct(top) >= 70 else None,
            "trend": _series(rides, pct, 0), "trend_label": "Deepest W' dip per ride (% of W')"}


def _power_curve(c):
    w = _f(c["profile"].get("weight_kg"))
    rows = query("""SELECT b.key, max(b.value) AS w FROM activity_bests b JOIN activities a USING (external_id)
                    WHERE b.sport = 'ride' AND a.superseded_by IS NULL AND a.start_time > now() - interval '90 days'
                      AND b.key IN (5, 60, 300, 1200) GROUP BY b.key;""")
    best = {float(r["key"]): float(r["w"]) for r in rows if r["w"]}
    if 1200.0 not in best:
        return None
    label = {5.0: "5 s", 60.0: "1 min", 300.0: "5 min", 1200.0: "20 min"}
    fmt = lambda k: f"{label[k]} {best[k]:.0f} W" + (f" ({best[k] / w:.1f})" if w else "")
    windows, _ = _windows()
    return {"value": f"{best[1200.0] / w:.2f} W/kg" if w else f"{best[1200.0]:.0f} W",
            "sub": "best 90 days, W (W/kg): " + " · ".join(fmt(k) for k in (5.0, 60.0, 300.0) if k in best)
                   + f" · {fmt(1200.0)}",
            "trend": [[x["end"], x["p20"]] for x in windows if x.get("p20")],
            "trend_label": "Best 20-min power per 4 weeks (W)"}


def _pedalling(c):
    rides = [a for a in _rides(c["acts"]) if (a["moving_time_sec"] or 0) >= 1800]
    recent = [a for a in rides if a["day"] >= c["today"] - timedelta(days=28)]
    cad = _median(_f(a["avg_cadence"]) for a in recent)
    lr = [a for a in rides if _f(a["avg_lr_balance"])]
    lr_now = _median(_f(a["avg_lr_balance"]) for a in lr if a["day"] >= c["today"] - timedelta(days=28))
    lr_usual = _median(_f(a["avg_lr_balance"]) for a in lr)
    if cad is None and lr_now is None:
        return None
    sub, status, verdict = [], None, None
    if lr_now is not None:
        sub.append(f"L/R {lr_now:.0f}/{100 - lr_now:.0f} (left/right)")
        off = abs(lr_now - 50)
        shifted = lr_usual is not None and abs(lr_now - lr_usual) >= 3
        status = "watch" if off > 3 or shifted else "good"
        verdict = ("Balance has shifted from your usual - worth a look (fit, strength, a niggle)." if shifted
                   else "Balance within the normal 48/52." if off <= 2 else "A slight imbalance - worth watching.")
    return {"value": f"{cad:.0f} rpm" if cad else "-", "sub": " · ".join(sub) or "median of the last 4 weeks",
            "status": status, "verdict": verdict, "trend": _series(lr, "avg_lr_balance", 1),
            "trend_label": "Left-leg share per ride (%)"}


def _decoupling(c):
    rides = [a for a in _rides(c["acts"]) if _steady_ride(a) and _f(a["decoupling_pct"]) is not None
             and abs(float(a["decoupling_pct"])) < 15]
    runs = [a for a in _runs(c["acts"]) if _f(a["steady_decoupling_pct"]) is not None
            and abs(float(a["steady_decoupling_pct"])) < 15]
    if not rides and not runs:
        return None
    r = _median(_f(a["decoupling_pct"]) for a in rides[-3:]) if rides else None
    u = _median(_f(a["steady_decoupling_pct"]) for a in runs[-3:]) if runs else None
    worst = max(x for x in (r, u) if x is not None)
    status = "good" if worst < 5 else "ok" if worst <= 8 else "watch"
    parts = [x for x in (r is not None and f"ride {r:+.1f}%", u is not None and f"run {u:+.1f}%") if x]
    return {"value": " · ".join(parts), "sub": "median of the last 3 steady sessions", "status": status,
            "verdict": {"good": "Under 5%: the aerobic base holds for these durations.",
                        "ok": "5-8%: the base is getting there.",
                        "watch": "Over 8%: heart rate runs away late - base, heat or fuelling."}[status],
            "trend": _series(rides, "decoupling_pct", 1) or _series(runs, "steady_decoupling_pct", 1),
            "trend_label": "Drift on steady rides (%)" if rides else "Drift on steady runs (%)"}


def _ef(c):
    rides = [a for a in _rides(c["acts"]) if _steady_ride(a) and _f(a["efficiency_factor"])]
    if len(rides) < 3:
        return None
    now = _median(_f(a["efficiency_factor"]) for a in rides[-5:])
    old = [a for a in rides if a["day"] <= c["today"] - timedelta(days=42)]
    before = _median(_f(a["efficiency_factor"]) for a in old[-5:]) if old else None
    windows, _ = _windows()
    z2 = next((x["aerobic"] for x in reversed(windows) if x.get("aerobic")), None)
    sub = " · ".join(x for x in (before and f"was {before:.2f} 6+ weeks ago",
                                 z2 and f"Zone 2 time only: {z2:.2f} W/beat") if x)
    status = verdict = None
    if before:
        ch = 100 * (now - before) / before
        status = "good" if ch >= 2 else "watch" if ch <= -3 else "ok"
        verdict = f"{ch:+.0f}% against 6+ weeks ago " + ("- aerobic fitness is moving up." if ch >= 2 else
                                                         "- going backwards." if ch <= -3 else "- holding.")
    return {"value": f"{now:.2f}", "sub": sub or "W per beat, steady rides", "status": status, "verdict": verdict,
            "trend": _series(rides, "efficiency_factor", 2), "trend_label": "EF on steady rides"}


def _interval_fade(c):
    acts = [a for a in c["acts"] if _f(a["work_fade_pct"]) is not None]
    if not acts:
        return None
    a = acts[-1]
    fade, creep = float(a["work_fade_pct"]), _f(a["work_hr_drift_bpm"])
    status = "good" if fade <= 3 else "ok" if fade <= 8 else "watch"
    return {"value": f"fade {fade:+.1f}%" + (f" · HR {creep:+.0f} bpm" if creep is not None else ""),
            "sub": f"last interval session: {_dmy(a['day'])}, {_name(a['name'])}",
            "status": status, "verdict": {"good": "Well paced - the last reps held.",
                                          "ok": "Hard but held together.", "watch": "The last reps faded a lot."}[status],
            "trend": _series(acts, "work_fade_pct", 1), "trend_label": "Fade per interval session (%)"}


def _lt1(c):
    from core import thresholds
    t = thresholds.current() or {}
    out = []
    for sport in ("ride", "run"):
        s = t.get(sport) or {}
        if s.get("hr"):
            out.append(f"{sport} LT1 {s['hr']:.0f} bpm" + (f" / {s['watts']:.0f} W" if s.get("watts") else ""))
    rr = t.get("indoor_rr") or {}
    if out:
        return {"value": " · ".join(out), "sub": f"from {sum((t.get(s) or {}).get('activities') or 0 for s in ('ride', 'run'))} sessions"}
    reasons = "; ".join(f"{s}: {(t.get(s) or {}).get('reason')}" for s in ("ride", "run") if (t.get(s) or {}).get("reason"))
    sub = reasons or "no RR-interval data yet"
    if rr.get("without") and not rr.get("with"):
        sub += f". Your last {rr['without']} indoor rides had no RR data - a chest strap paired as HR source adds it."
    return {"value": "not measured yet", "sub": sub}


def _polarisation(c):
    def split(acts):
        z = [0.0] * 7
        for a in acts:
            for i, s in enumerate((a.get("hr_zones") or [])[:7]):
                z[i] += float(s or 0)
        tot = sum(z)
        return (100 * sum(z[:2]) / tot, 100 * z[2] / tot, 100 * sum(z[3:]) / tot) if tot else None
    today = c["today"]
    now = split([a for a in c["acts"] if a["day"] > today - timedelta(days=28)])
    if not now:
        return None
    trend = []
    for i in range(11, -1, -1):
        end = today - timedelta(days=7 * i)
        s = split([a for a in c["acts"] if end - timedelta(days=6) <= a["day"] <= end])
        if s:
            trend.append([end.isoformat(), round(s[0])])
    lo, mid, hi = now
    status = "good" if lo >= 75 and mid <= 15 else "watch" if mid >= 25 else "ok"
    return {"value": f"{lo:.0f} / {mid:.0f} / {hi:.0f} %", "sub": "easy / moderate / hard, heart-rate time, 4 weeks",
            "status": status, "verdict": {"good": "A polarised / pyramidal distribution, as the pros train.",
                                          "ok": "Mostly easy, with a fair amount in the middle.",
                                          "watch": "A lot of grey-zone time - easy days easier, hard days harder."}[status],
            "trend": trend, "trend_label": "Easy share per week (%)"}


def _durability(c):
    windows, _ = _windows()
    pts = [[x["end"], round(100 * x["late_power"])] for x in windows if x.get("late_power")]
    if not pts:
        return None
    v = pts[-1][1]
    status = "good" if v >= 95 else "ok" if v >= 90 else "watch"
    w = _f(c["profile"].get("weight_kg"))
    return {"value": f"{v}% of FTP", "sub": f"best 20 min after {15 * w:,.0f} kJ, last 4 weeks" if w else
            "best 20 min after 15 kJ/kg, last 4 weeks", "status": status,
            "verdict": {"good": "Durable: the late power is there.", "ok": "OK - some fade after the work.",
                        "watch": "Late power fades - long rides with late efforts build it."}[status],
            "trend": pts, "trend_label": "Late 20-min power per 4 weeks (% of FTP)"}


def _fuel(c):
    rides = [a for a in _rides(c["acts"]) if a["carbs"] and (a["moving_time_sec"] or 0) >= 5400]
    if not rides:
        return None
    gph = lambda a: float(a["carbs"]) / (a["moving_time_sec"] / 3600)
    a = rides[-1]
    avg = _median(gph(x) for x in rides[-6:])
    return {"value": f"{gph(a):.0f} g/h", "sub": f"burned on the last long ride ({_dmy(a['day'])}, "
            f"{float(a['carbs']):.0f} g) · median of the last {min(6, len(rides))}: {avg:.0f} g/h",
            "verdict": "On rides like these, eating 60-90 g of carbs an hour keeps the late power.",
            "trend": _series(rides, gph, 0), "trend_label": "Carbs burned per hour, long rides (g/h)"}


def _cs(c):
    from core import thresholds
    cs = (thresholds.current() or {}).get("cs") or {}
    if not cs.get("cs"):
        return None
    src = ("from your test on " + _dmy(cs["day"])) if cs.get("source") == "test" and cs.get("day") else \
        "estimated from training runs"
    if cs.get("test_unusable"):
        src += f" (the test on {_dmy(cs['test_unusable'])} wasn't usable)"
    return {"value": _pace(float(cs["cs"])), "sub": f"D' {cs['d_prime']:.0f} m · {src}" if cs.get("d_prime") else src}


def _run_economy(c):
    windows, rep = _windows()
    pts = [[x["end"], x["run_economy"]] for x in windows if x.get("run_economy")]
    if not pts:
        return None
    t = ((rep.get("sports") or {}).get("run") or {}).get("trends", {}).get("run_economy")
    status = {"up": "good", "flat": "ok", "down": "watch"}.get(t)
    return {"value": f"{pts[-1][1]:.2f} m/beat", "sub": "easy runs, last 4 weeks", "status": status,
            "verdict": {"up": "Improving: more distance per heartbeat.", "flat": "Holding steady.",
                        "down": "Fewer metres per beat than before."}.get(t),
            "trend": pts, "trend_label": "Metres per heartbeat, easy runs, per 4 weeks"}


def _run_form(c):
    runs = [a for a in _runs(c["acts"]) if _f(a["avg_cadence"]) and (a["moving_time_sec"] or 0) >= 1200]
    if not runs:
        return None
    a = runs[-1]
    spm = lambda r: 2 * float(r["avg_cadence"])
    sub = [f"step {float(a['stride']):.2f} m" if a["stride"] else None,
           f"GAP {_pace(a['gap'])}" if a["gap"] else None,
           f"pace {_pace(a['average_speed_mps'])}" if a["average_speed_mps"] else None]
    return {"value": f"{spm(a):.0f} spm", "sub": " · ".join(x for x in sub if x) + f" - last run, {_dmy(a['day'])}",
            "trend": _series(runs, spm, 0), "trend_label": "Cadence per run (spm)"}


def _hrv(c):
    d = [r for r in c["daily"] if r["hrv"] is not None]
    if not d:
        return None
    last = d[-1]
    wk, lo, hi = _f(last["hrv_weekly_avg"]), _f(last["hrv_baseline_low"]), _f(last["hrv_baseline_high"])
    status = verdict = None
    if wk and lo and hi:
        status = "good" if lo <= wk <= hi else "watch" if wk < lo else "ok"
        verdict = ("7-day average inside your normal range." if status == "good" else
                   "7-day average below your normal range - fatigue or stress." if status == "watch" else
                   "7-day average above your normal range.")
    sub = " · ".join(x for x in (wk and f"7-day avg {wk:.0f} ms", lo and hi and f"normal {lo:.0f}-{hi:.0f} ms",
                                 f"night of {_dmy(last['day'])}") if x)
    return {"value": f"{float(last['hrv']):.0f} ms", "sub": sub, "status": status, "verdict": verdict,
            "trend": _series(d, "hrv", 0), "trend_label": "Overnight HRV (ms)"}


def _rhr(c):
    d = [r for r in c["daily"] if r["resting_hr"] is not None]
    if not d:
        return None
    last = d[-1]
    rhr, avg, br = float(last["resting_hr"]), _f(last["resting_hr_7d_avg"]), _f(last["sleep_respiration"])
    status = verdict = None
    if avg:
        diff = rhr - avg
        status = "good" if diff <= 3 else "ok" if diff < 5 else "watch"
        verdict = f"{diff:+.0f} bpm against the 7-day average" + (" - normal." if diff < 5 else
                                                                   " - take it easy, watch for illness.")
    sub = " · ".join(x for x in (avg and f"7-day avg {avg:.0f}", br and f"breathing {br:.1f}/min overnight") if x)
    return {"value": f"{rhr:.0f} bpm", "sub": sub, "status": status, "verdict": verdict,
            "trend": _series(d, "resting_hr", 0), "trend_label": "Resting heart rate (bpm)"}


YOURS = {"ftp": _ftp, "load": _load, "ramp": _ramp, "monotony": _monotony_topic, "tss": _tss,
         "sweet_spot": _sweet_spot, "cp_wprime": _cp, "wbal": _wbal, "power_curve": _power_curve,
         "pedalling": _pedalling, "decoupling": _decoupling, "ef": _ef, "interval_fade": _interval_fade,
         "lt1": _lt1, "polarisation": _polarisation, "durability": _durability, "fuel": _fuel, "cs": _cs,
         "run_economy": _run_economy, "run_form": _run_form, "hrv": _hrv, "rhr": _rhr}


def page(today: date | None = None) -> dict:
    """The Knowledge page: groups, and per topic the text plus the athlete's own number."""
    from core.schedule import TZ
    today = today or datetime.now(TZ).date()
    ctx = {"today": today}
    for key, fn in (("acts", _activities), ("profile", _profile), ("daily", _daily)):
        try:
            ctx[key] = fn()
        except Exception:
            logger.warning(f"Knowledge: {key} unavailable", exc_info=True)
            ctx[key] = [] if key != "profile" else {}
    topics = []
    for tid, (group, title, what, pros, read) in TOPICS.items():
        try:
            yours = YOURS[tid](ctx)
        except Exception:
            logger.warning(f"Knowledge topic {tid} failed", exc_info=True)
            yours = None
        topics.append({"id": tid, "group": group, "title": title, "what": what, "pros": pros, "read": read,
                       "yours": yours})
    return {"generated": datetime.now(TZ).isoformat(timespec="minutes"),
            "groups": [{"id": g, "title": t} for g, t in GROUPS], "topics": topics}


# --- one activity's pro numbers (the Last workout card) ---

def for_activity(external_id: str) -> list[dict]:
    """[{label, value, topic}] for one activity: the numbers beyond time, distance and speed."""
    rows = query("""
        SELECT a.type, a.moving_time_sec, a.normalized_power_w, a.intensity_factor, a.variability_index,
               a.efficiency_factor, a.decoupling_pct, a.avg_cadence, a.avg_lr_balance, a.average_speed_mps,
               (a.raw_payload->>'icu_joules')::float AS joules,
               (a.raw_payload->>'icu_max_wbal_depletion')::float AS wbal,
               (a.raw_payload->>'carbs_used')::float AS carbs,
               (a.raw_payload->>'gap')::float AS gap, (a.raw_payload->>'average_stride')::float AS stride,
               a.raw_payload->'icu_hr_zone_times' AS hr_zones,
               x.steady_decoupling_pct, x.work_fade_pct, x.work_hr_drift_bpm, x.kj_before_work
        FROM activities a LEFT JOIN activity_analysis x USING (external_id)
        WHERE a.external_id = %s AND a.superseded_by IS NULL;""", (external_id,))
    if not rows:
        return []
    a = rows[0]
    out = []

    def add(label, value, topic):
        if value:
            out.append({"label": label, "value": value, "topic": topic})
    hours = (a["moving_time_sec"] or 0) / 3600
    if a["type"] in RIDE:
        if_ = _f(a["intensity_factor"])
        if_ = if_ / 100 if if_ and if_ > 2 else if_
        add("IF", if_ and f"{if_:.2f}", "tss")
        add("VI", _f(a["variability_index"]) and f"{float(a['variability_index']):.2f}", "tss")
        add("EF", _f(a["efficiency_factor"]) and f"{float(a['efficiency_factor']):.2f}", "ef")
        dec = _f(a["decoupling_pct"])
        add("HR drift", dec is not None and abs(dec) < 15 and f"{dec:+.1f}%", "decoupling")
        add("Work", a["joules"] and f"{a['joules'] / 1000:,.0f} kJ", "durability")
        add("Hard part after", _f(a["kj_before_work"]) and f"{float(a['kj_before_work']):,.0f} kJ", "durability")
        wp = _f(_profile().get("w_prime_j")) if a["wbal"] else None
        add("W' used", wp and f"{min(100, 100 * a['wbal'] / wp):.0f}%", "wbal")
        add("Carbs burned", a["carbs"] and hours and f"{a['carbs'] / hours:.0f} g/h", "fuel")
        lr = _f(a["avg_lr_balance"])
        add("L/R", lr and f"{lr:.0f}/{100 - lr:.0f}", "pedalling")
        add("Cadence", _f(a["avg_cadence"]) and f"{float(a['avg_cadence']):.0f} rpm", "pedalling")
    elif a["type"] in RUN:
        dec = _f(a["steady_decoupling_pct"])
        add("HR drift", dec is not None and abs(dec) < 15 and f"{dec:+.1f}%", "decoupling")
        add("GAP", a["gap"] and _pace(a["gap"]), "run_form")
        add("Cadence", _f(a["avg_cadence"]) and f"{2 * float(a['avg_cadence']):.0f} spm", "run_form")
        add("Step", a["stride"] and f"{a['stride']:.2f} m", "run_form")
    fade = _f(a["work_fade_pct"])
    add("Interval fade", fade is not None and f"{fade:+.1f}%", "interval_fade")
    hz = [float(s or 0) for s in (a["hr_zones"] or [])[:7]]
    if sum(hz):
        add("Easy / mid / hard", f"{100 * sum(hz[:2]) / sum(hz):.0f}/{100 * hz[2] / sum(hz):.0f}/"
            f"{100 * sum(hz[3:]) / sum(hz):.0f}%", "polarisation")
    return out
