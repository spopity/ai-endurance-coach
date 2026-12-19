"""
Aggregates athlete state from athlete_twin_v2 into the single context dict
the coaching agents will reason over. Successor to the old ai-coach's
metrics_utils.py, but reads Intervals.icu's own CTL/ATL/ramp_rate directly
from daily_metrics instead of re-deriving them from a raw TSS history.
"""
import json
import logging
import re
from datetime import datetime, date, timedelta

from core.db import get_connection
from core.focus import adjust_focus_text, get_focus
from core.gym import gym_focus
from core import availability
from core.feedback import context as feedback_context
from core.periodization import GOAL_NO_RACE, return_status, training_days

logger = logging.getLogger("AI_COACH_V1.metrics")

RECENT_ACTIVITY_COLUMNS = """
    id, external_id, source, start_time, type, name,
    distance_m, elapsed_time_sec, moving_time_sec, total_elevation_gain_m,
    avg_power_w, normalized_power_w, intensity_factor, training_load,
    efficiency_factor, decoupling_pct, variability_index,
    avg_hr, max_hr, avg_cadence, avg_lr_balance,
    feel, rpe, icu_ctl_at_time, icu_atl_at_time
"""


def _jsonify(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _clean_row(row: dict) -> dict:
    return {k: _jsonify(v) for k, v in row.items()}


def load_athlete_profile(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT ftp, fthr, weight_kg, max_hr, resting_hr, eftp, w_prime_j, p_max_w, eftp_day,
                   source, synced_at, updated_at
            FROM athlete_profile WHERE id = 1;
        """)
        row = cur.fetchone()
        if not row:
            logger.warning("athlete_profile is empty - using hardcoded fallback.")
            return {"ftp": 250, "fthr": 165, "weight_kg": 75}
        profile = _clean_row(dict(row))
        profile.update(training_ftp(cur, profile.get("ftp"), profile.get("eftp")))
        return profile


# The FTP that targets are built on (the athlete's rule): a tested FTP is used for 8 weeks (a
# test is suggested from 6); once
# it hasn't been updated or retested for EFTP_FALLBACK_DAYS, Intervals.icu's eFTP (from recent
# maximal efforts) is used instead until the next test. The same rule judges past rides
# (ftp_on), so progression and the progress check measure every ride against the FTP the
# athlete was training with that day.
FTP_TEST_DUE_DAYS = 42          # 6 weeks: time for a test
EFTP_FALLBACK_DAYS = 56         # 8 weeks without one: train on eFTP
FTP_TEST_NAME = re.compile(r"\b(ftp|ramp)\b.*\btest\b|\btest\b.*\bftp\b|\b20 ?min(ute)?s? test\b", re.I)
CYCLING_TYPES = ("Ride", "VirtualRide", "GravelRide", "MountainBikeRide")


def training_ftp(cur, ftp, eftp) -> dict:
    """{ftp (the one to train with), ftp_set, ftp_source, ftp_updated, ftp_age_days, ftp_test_due}.
    'Updated' is the later of: the first ride with the current set FTP (Intervals.icu stamps
    each activity with the FTP at the time) and the last ride named like an FTP test."""
    out = {"ftp_set": ftp, "ftp_source": "set", "ftp_updated": None, "ftp_age_days": None, "ftp_test_due": False}
    if not ftp:
        return {**out, "ftp": ftp}
    cur.execute("""
        SELECT start_time::date AS day, ftp_at_time, name FROM activities
        WHERE superseded_by IS NULL AND type = ANY(%s) AND ftp_at_time IS NOT NULL
        ORDER BY start_time DESC LIMIT 2000;
    """, (list(CYCLING_TYPES),))
    since = None
    rows = cur.fetchall()
    for r in rows:
        if round(float(r["ftp_at_time"])) != round(float(ftp)):
            break
        since = r["day"]
    tests = [r["day"] for r in rows if FTP_TEST_NAME.search(r["name"] or "")]
    updated = max([d for d in (since, tests[0] if tests else None) if d], default=None)
    age = (date.today() - updated).days if updated else None
    out.update(ftp_updated=updated.isoformat() if updated else None, ftp_age_days=age,
               ftp_test_due=age is None or age > FTP_TEST_DUE_DAYS)
    value, source = ftp_on(ftp, updated, date.today(), eftp)
    return {**out, "ftp": value, "ftp_source": source}


def ftp_on(set_ftp, updated: date | None, on: date, eftp) -> tuple:
    """(FTP to train with on day `on`, 'set' | 'eftp'): the set FTP while it was updated or
    tested within EFTP_FALLBACK_DAYS, else eFTP (when there is one)."""
    age = (on - updated).days if updated else None
    if (age is None or age > EFTP_FALLBACK_DAYS) and eftp:
        return round(float(eftp)), "eftp"
    return set_ftp, "set"


def ftp_history(rides: list[dict]) -> list:
    """The training FTP of each ride, by ftp_on() as it stood that day. `rides` oldest first,
    each with day, ftp_at_time (Intervals.icu's set FTP that day), eftp (its rolling eFTP) and
    name. The set FTP counts as updated on the first ride with a new value or an FTP test."""
    out, since, last_value, last_test = [], None, None, None
    for r in rides:
        value = r.get("ftp_at_time")
        if value is not None and (last_value is None or round(float(value)) != round(float(last_value))):
            since, last_value = r["day"], value
        if FTP_TEST_NAME.search(r.get("name") or ""):
            last_test = r["day"]
        updated = max([d for d in (since, last_test) if d], default=None)
        out.append(ftp_on(value, updated, r["day"], r.get("eftp"))[0] if value or r.get("eftp") else None)
    return out


# Set FTP vs Intervals.icu eFTP: eFTP sinking is often just a lack of recent hard
# efforts, so drift is flagged for the athlete to act on - never applied silently.
EFTP_BELOW_PCT = 5
EFTP_ABOVE_PCT = 3


def ftp_drift(ftp, eftp, profile: dict | None = None) -> dict | None:
    """Compares set FTP with eFTP. Returns {pct, status, message} or None without data.
    status: "below" (eFTP >5% lower), "above" (eFTP >3% higher) or "ok". With `profile`
    (load_athlete_profile), says when targets already use eFTP and when a test is due."""
    if not ftp or not eftp:
        return None
    pct = round((float(eftp) / float(ftp) - 1) * 100, 1)
    p = profile or {}
    when = f"last updated {p['ftp_age_days']} days ago" if p.get("ftp_age_days") is not None else "no update found"
    if p.get("ftp_source") == "eftp":
        return {"pct": pct, "status": "below" if pct < 0 else "above" if pct > 0 else "due", "message": (
            f"No FTP test for over {EFTP_FALLBACK_DAYS // 7} weeks ({when}), so targets use eFTP {eftp:.0f} W "
            f"instead of your set FTP {ftp:.0f} W. Do an FTP test (ramp or 20 min) and update FTP in Intervals.icu - "
            "targets go back to the set FTP from then.")}
    if pct <= -EFTP_BELOW_PCT and p.get("ftp_age_days") is not None and p["ftp_age_days"] <= EFTP_FALLBACK_DAYS:
        status = "below"
        message = (f"eFTP {eftp:.0f} W is {abs(pct):.0f}% below your set FTP {ftp:.0f} W, but FTP was {when} - "
                   "eFTP is probably just missing recent maximal efforts. Targets stay on the set FTP; after "
                   f"{EFTP_FALLBACK_DAYS // 7} weeks without a test they switch to eFTP.")
    elif pct <= -EFTP_BELOW_PCT:
        status = "below"
        message = (f"eFTP {eftp:.0f} W is {abs(pct):.0f}% below your set FTP {ftp:.0f} W - power targets may be "
                   "too high. Do an FTP test or a hard 20-min effort; if it confirms, lower FTP in Intervals.icu.")
    elif pct >= EFTP_ABOVE_PCT:
        status = "above"
        message = (f"eFTP {eftp:.0f} W is {pct:.0f}% above your set FTP {ftp:.0f} W - your FTP looks outdated. "
                   "Raise it in Intervals.icu so zones and targets keep up.")
    else:
        status = "ok"
        message = f"eFTP {eftp:.0f} W agrees with your set FTP {ftp:.0f} W."
    if p.get("ftp_test_due"):
        message += (f" FTP {when} - the next FTP test is in the test calendar (core/testing.py: the end of a "
                    f"recovery week); after {EFTP_FALLBACK_DAYS // 7} weeks without one, targets use eFTP.")
        status = "due" if status == "ok" else status
    return {"pct": pct, "status": status, "message": message}


def load_latest_wellness(conn) -> dict:
    """Most recent daily_metrics row, whatever day that happens to be."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT day, ctl, atl, ramp_rate, sleep_score, sleep_duration_sec,
                   resting_hr, hrv, weight_kg, steps
            FROM daily_metrics
            ORDER BY day DESC
            LIMIT 1;
        """)
        row = cur.fetchone()
        if not row:
            logger.warning("daily_metrics is empty - no wellness/PMC data available yet.")
            return {}
        wellness = _clean_row(dict(row))
        if wellness.get("sleep_duration_sec") is not None:
            wellness["sleep_duration_hours"] = round(wellness["sleep_duration_sec"] / 3600, 2)
        ctl, atl = wellness.get("ctl"), wellness.get("atl")
        wellness["tsb"] = round(ctl - atl, 1) if ctl is not None and atl is not None else None
        return wellness


def load_recent_activities(conn, limit: int = 5) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT {RECENT_ACTIVITY_COLUMNS}
            FROM activities
            WHERE superseded_by IS NULL
            ORDER BY start_time DESC
            LIMIT %s;
        """, (limit,))
        rows = [_clean_row(dict(r)) for r in cur.fetchall()]
        for r in rows:
            if r.get("distance_m"):
                r["distance_km"] = round(r["distance_m"] / 1000, 2)
            if r.get("moving_time_sec"):
                r["duration_hours"] = round(r["moving_time_sec"] / 3600, 2)
            if gym := gym_focus(r.get("type"), r.get("name")):
                r["gym_focus"] = gym
        return rows


RACE_NAME = r"\m(race|racing|marathon|maraton|half|semi|parkrun|crono|time trial|tt|gran fondo|granfondo)\M|\mpr\M"
SEARCH_SORTS = {"date": "start_time DESC", "distance": "distance_m DESC NULLS LAST",
                "duration": "moving_time_sec DESC NULLS LAST", "load": "training_load DESC NULLS LAST",
                "pace": "(moving_time_sec / NULLIF(distance_m, 0)) ASC NULLS LAST",
                "power": "COALESCE(normalized_power_w, avg_power_w) DESC NULLS LAST"}


def _hms(sec) -> str:
    sec = int(round(sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _pace_txt(sec_per_km) -> str:
    sec = int(round(sec_per_km))
    return f"{sec // 60}:{sec % 60:02d}/km"


def search_historical_activities(sport_type: str = "", min_distance_meters: float = 0, start_date: str | None = None,
                                 end_date: str | None = None, name_contains: str | None = None,
                                 races_only: bool = False, sort: str = "date", limit: int = 10) -> str:
    """The athlete's whole history: each match with its name, date, distance, moving time, pace (runs),
    heart rate, power, load, the planned workout and whether it was a race (the race flag, or a name
    like 'marathon', 'race', 'half', 'parkrun')."""
    if sort not in SEARCH_SORTS:
        return f"sort must be one of {', '.join(SEARCH_SORTS)}."
    limit = max(1, min(int(limit or 10), 50))
    where, params = ["superseded_by IS NULL"], []
    if sport_type:
        where.append("type ILIKE %s")
        params.append(f"%{sport_type}%")
    if min_distance_meters:
        where.append("distance_m >= %s")
        params.append(min_distance_meters)
    try:
        if start_date:
            where.append("start_time >= %s")
            params.append(date.fromisoformat(start_date))
        if end_date:
            where.append("start_time < %s")
            params.append(date.fromisoformat(end_date) + timedelta(days=1))
    except ValueError:
        return "Dates must be YYYY-MM-DD."
    if name_contains:
        where.append("(name ILIKE %s OR name_before_strava ILIKE %s OR planned_name ILIKE %s)")
        params += [f"%{name_contains}%"] * 3
    race_sql = f"(race OR name ~* '{RACE_NAME}' OR COALESCE(name_before_strava, '') ~* '{RACE_NAME}')"
    if races_only:
        where.append(race_sql)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT external_id, start_time, type, name, planned_name, distance_m, moving_time_sec,
                       total_elevation_gain_m, avg_hr, max_hr, avg_power_w, normalized_power_w, training_load,
                       planned_load, compliance_pct, rpe, race, {race_sql} AS is_race,
                       COALESCE((raw_payload->>'max_speed')::float, 0) > 15
                           AND distance_m / NULLIF(moving_time_sec, 0) >= 4 AND type ILIKE '%%run%%' AS not_a_run,
                       count(*) OVER () AS total
                FROM activities WHERE {" AND ".join(where)}
                ORDER BY {SEARCH_SORTS[sort]} LIMIT %s;
            """, (*params, limit))
            rows = cur.fetchall()
        if not rows:
            return "No activities found matching that criteria."
        out = [f"Found {rows[0]['total']} activities (showing {len(rows)}, sorted by {sort}):"]
        for r in rows:
            parts = [f"{r['start_time']:%Y-%m-%d %H:%M}", r["type"], f"'{r['name']}'"]
            if r["planned_name"] and r["planned_name"] != r["name"]:
                parts.append(f"(planned: {r['planned_name']})")
            if r["race"]:
                parts.append("[RACE]")
            elif r["is_race"]:
                parts.append("[race? by its name]")
            if r["not_a_run"]:
                parts.append("[vehicle speeds: probably a ride saved as a run]")
            if r["distance_m"]:
                parts.append(f"{r['distance_m'] / 1000:.2f} km")
            if r["moving_time_sec"]:
                parts.append(f"moving {_hms(r['moving_time_sec'])}")
                if r["distance_m"] and r["type"] in ("Run", "TrailRun", "VirtualRun"):
                    parts.append(f"pace {_pace_txt(r['moving_time_sec'] / r['distance_m'] * 1000)}")
            if r["total_elevation_gain_m"]:
                parts.append(f"+{r['total_elevation_gain_m']:.0f} m")
            if r["avg_hr"]:
                parts.append(f"HR {r['avg_hr']:.0f}/{r['max_hr'] or 0:.0f}")
            if r["normalized_power_w"] or r["avg_power_w"]:
                parts.append(f"power {r['avg_power_w'] or 0:.0f} W avg, NP {r['normalized_power_w'] or 0:.0f} W")
            if r["training_load"] is not None:
                load = f"load {r['training_load']:.0f}"
                if r["planned_load"]:
                    load += f" (planned {r['planned_load']:.0f})"
                parts.append(load)
            if r["compliance_pct"] is not None:
                parts.append(f"compliance {r['compliance_pct']:.0f}%")
            if r["rpe"]:
                parts.append(f"RPE {r['rpe']}")
            parts.append(f"id {r['external_id']}")
            out.append("- " + ", ".join(parts))
        return "\n".join(out)
    except Exception as e:
        logger.error(f"Database error in search_historical_activities: {e}", exc_info=True)
        return f"Database error: {str(e)}"
    finally:
        conn.close()


# ~2 years of daily rows: enough for a year-over-year seasonal comparison while keeping the
# tool result (one JSON object per day) a reasonable size for the LLM context.
HISTORICAL_WELLNESS_MAX_DAYS = 731


def get_historical_wellness_data(start_date: str, end_date: str) -> str:
    """Daily wellness rows (HRV, resting HR, sleep, CTL/ATL/TSB) from daily_metrics for an
    inclusive date range, as a JSON array ordered by date - so agents can look at seasonal
    trends or past baselines beyond the single latest day in metrics_context.
    """
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return f"Invalid date: start_date='{start_date}', end_date='{end_date}'. Use YYYY-MM-DD."
    if start > end:
        return f"start_date ({start_date}) is after end_date ({end_date})."
    if (end - start).days + 1 > HISTORICAL_WELLNESS_MAX_DAYS:
        return (f"Date range too long ({(end - start).days + 1} days). Query at most "
                f"{HISTORICAL_WELLNESS_MAX_DAYS} days at a time, e.g. one call per season or year.")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT day AS date, hrv, resting_hr, sleep_score,
                       ROUND(sleep_duration_sec / 3600.0, 2)::float AS sleep_duration_hours,
                       ctl, atl,
                       ROUND((ctl - atl)::numeric, 1)::float AS tsb
                FROM daily_metrics
                WHERE day BETWEEN %s AND %s
                ORDER BY day;
            """, (start, end))
            rows = [_clean_row(dict(r)) for r in cur.fetchall()]
        if not rows:
            return f"No wellness data found between {start_date} and {end_date}."
        return json.dumps(rows)
    except Exception as e:
        logger.error(f"Database error in get_historical_wellness_data: {e}", exc_info=True)
        return f"Database error: {str(e)}"
    finally:
        conn.close()


def _format_duration(total_seconds) -> str:
    """Formats a duration in seconds: 'Ns' under a minute, 'Mm Ss' once it
    reaches a minute - e.g. 45 -> '45s', 85 -> '1m 25s', 1542 -> '25m 42s'."""
    total_seconds = int(round(total_seconds))
    if total_seconds < 60:
        return f"{total_seconds}s"
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}m {seconds}s"


def _reformat_interval_summary(intervals: list) -> list:
    """Intervals.icu gives these as pre-formatted strings like '8x 85s 316w' -
    rewrite just the seconds portion through _format_duration for consistency
    with the rest of this function's output."""
    return [re.sub(r"(\d+)s", lambda m: _format_duration(int(m.group(1))), s) for s in intervals]


def _interval_line(r: dict, run: bool) -> str:
    parts = [f"{r['idx'] + 1}. {r['kind']}"]
    if r.get("label"):
        parts[0] += f" '{r['label']}'"
    plan = f" (planned {_format_duration(r['planned_sec'])}" + (f", {r['target']}" if r.get("target") else "") + ")" \
        if r.get("planned_sec") else ""
    parts.append(f"{_format_duration(r['duration_sec'])}{plan} at {_format_duration(r['start_sec'])}")
    if r.get("distance_m"):
        parts.append(f"{r['distance_m']:.0f} m")
    if run and r.get("pace_sec_per_km"):
        parts.append(_pace_txt(r["pace_sec_per_km"]))
    elif r.get("speed_mps") and not run:
        parts.append(f"{r['speed_mps'] * 3.6:.1f} km/h")
    if r.get("avg_power_w"):
        parts.append(f"{r['avg_power_w']:.0f} W" + (f" (NP {r['np_w']:.0f})" if r.get("np_w") else ""))
    if r.get("avg_hr"):
        parts.append(f"HR {r['avg_hr']:.0f} avg / {r['max_hr']:.0f} max")
    if r.get("avg_cadence"):
        parts.append(f"cadence {r['avg_cadence']:.0f}")
    return ", ".join(parts)


def _session_lines(external_id: str, run: bool) -> list[str]:
    """The real intervals (core/session_analysis.py; analysed now if it hasn't been yet), the in-session
    numbers and a fitness test's result."""
    from core import session_analysis
    st = session_analysis.stored(external_id)
    lines = []
    if st:
        how = {"plan+ai": "the planned workout laid over the effort (AI, checked by code)",
               "plan+code": "the planned workout laid over the effort",
               "efforts": "the clear efforts in the recording (no planned workout)"}.get(st["method"])
        if st["intervals"] and how:
            lines.append(f"Real intervals ({how} - not the watch's laps):")
            lines += ["  " + _interval_line(r, run) for r in st["intervals"]]
        elif st.get("note"):
            lines.append(f"Intervals: none separate ({st['note']}).")
        m = st.get("metrics") or {}
        extra = []
        if st.get("kj_total") is not None:
            extra.append(f"work {st['kj_total']:.0f} kJ" + (f", {st['kj_before_work']:.0f} kJ before the first work interval"
                                                         if st.get("kj_before_work") is not None else ""))
        if st.get("steady_decoupling_pct") is not None:
            extra.append(f"decoupling of the steady part only ({m.get('steady_stretch')}): {st['steady_decoupling_pct']}%")
        if st.get("work_hr_drift_bpm") is not None:
            extra.append(f"HR drift first->last rep ({m.get('reps_compared')}): {st['work_hr_drift_bpm']:+.0f} bpm")
        if st.get("work_fade_pct") is not None:
            extra.append(f"output first->last rep: {st['work_fade_pct']:+.1f}%")
        if extra:
            lines.append("Inside the session: " + "; ".join(extra))
    from core.overview import query
    for t in query("SELECT * FROM fitness_tests WHERE external_id = %s;", (external_id,)):
        verdict = "usable" if t["valid"] else f"NOT usable: {t['reason']}"
        lines.append(f"Fitness test ({t['kind']}): {verdict}. Result {json.dumps(t['result'])}, inputs {json.dumps(t['inputs'])}")
    return lines


def _payload_lines(raw: dict, row: dict) -> list[str]:
    run = row["type"] in ("Run", "TrailRun", "VirtualRun")
    lines = []
    if row.get("planned_name"):
        plan = f"Planned workout: '{row['planned_name']}'"
        if row.get("planned_load") is not None:
            plan += f", planned load {row['planned_load']:.0f} (done {row.get('training_load') or 0:.0f})"
        if row.get("planned_moving_time_sec"):
            plan += f", planned {_format_duration(row['planned_moving_time_sec'])}"
        if row.get("compliance_pct") is not None:
            plan += (f", compliance {row['compliance_pct']:.0f}% (Intervals.icu: done load / planned load - "
                     "steps done as written can still give under 100% when the planned load was estimated high)")
        lines.append(plan)
        if row.get("planned_steps"):
            lines.append("Planned steps: " + "; ".join(
                f"{st['label'] or st['kind']} {_format_duration(st['sec'])}" + (f" {st['target']}" if st.get("target") else "")
                for st in row["planned_steps"]))
    energy = []
    if raw.get("icu_joules"):
        energy.append(f"{raw['icu_joules'] / 1000:.0f} kJ")
    if raw.get("icu_joules_above_ftp") is not None:
        energy.append(f"{raw['icu_joules_above_ftp'] / 1000:.1f} kJ above FTP")
    if raw.get("icu_max_wbal_depletion") is not None:
        energy.append(f"max W' depletion {raw['icu_max_wbal_depletion'] / 1000:.1f} kJ")
    if raw.get("carbs_used"):
        energy.append(f"~{raw['carbs_used']} g carbs used")
    if raw.get("calories"):
        energy.append(f"{raw['calories']} kcal")
    if energy:
        lines.append("Energy: " + ", ".join(energy))
    effort = []
    if raw.get("icu_rpe"):
        effort.append(f"RPE on Intervals.icu {raw['icu_rpe']}")
    if row.get("rpe") is not None and row.get("rpe") != raw.get("icu_rpe"):
        effort.append(f"RPE stored {row['rpe']}")
    if raw.get("feel"):
        effort.append(f"feel {raw['feel']} (1 strong - 5 weak)")
    if raw.get("session_rpe"):
        effort.append(f"session RPE {raw['session_rpe']}")
    if raw.get("icu_intensity") is not None:
        effort.append(f"intensity {raw['icu_intensity']:.0f}%")
    if raw.get("trimp"):
        effort.append(f"TRIMP {raw['trimp']:.0f}")
    if effort:
        lines.append("Effort: " + ", ".join(effort))
    if run:
        r = []
        if raw.get("gap"):
            r.append(f"grade-adjusted pace {_pace_txt(1000 / raw['gap'])}")
        if raw.get("average_cadence"):
            r.append(f"cadence {raw['average_cadence'] * (2 if raw['average_cadence'] < 120 else 1):.0f} spm")
        if raw.get("average_stride"):
            r.append(f"stride {raw['average_stride']:.2f} m")
        for k, label in (("average_vertical_oscillation", "vertical oscillation"),
                         ("average_ground_contact_time", "ground contact"),
                         ("average_vertical_ratio", "vertical ratio")):
            if raw.get(k):
                r.append(f"{label} {raw[k]}")
        if r:
            lines.append("Running: " + ", ".join(r))
        for k, label in (("pace_zone_times", "Pace zone time"), ("gap_zone_times", "GAP zone time")):
            if raw.get(k):
                lines.append(f"{label}: " + ", ".join(f"Z{i + 1}={_format_duration(x)}" for i, x in enumerate(raw[k]) if x))
    else:
        b = []
        for k, label in (("icu_weighted_avg_watts", "NP"), ("icu_average_watts", "avg"), ("icu_ftp", "FTP then"),
                         ("icu_variability_index", "VI"), ("icu_efficiency_factor", "EF"), ("decoupling", "decoupling %"),
                         ("icu_power_hr", "power:HR"), ("coasting_time", "coasting s"), ("avg_lr_balance", "L/R balance")):
            if raw.get(k) is not None:
                v = raw[k]
                b.append(f"{label} {v:.2f}" if isinstance(v, float) and v < 10 else f"{label} {v:.0f}" if isinstance(v, float)
                         else f"{label} {v}")
        if b:
            lines.append("Power: " + ", ".join(b))
    if raw.get("has_weather"):
        w = [f"{raw['average_weather_temp']:.0f}°C" if raw.get("average_weather_temp") is not None else None,
             f"feels {raw['average_feels_like']:.0f}°C" if raw.get("average_feels_like") is not None else None,
             f"wind {raw['average_wind_speed'] * 3.6:.0f} km/h" if raw.get("average_wind_speed") is not None else None,
             f"gusts {raw['average_wind_gust'] * 3.6:.0f} km/h" if raw.get("average_wind_gust") else None,
             f"headwind {raw['headwind_percent']:.0f}% of the time" if raw.get("headwind_percent") is not None else None,
             f"rain {raw['max_rain']} mm/h max" if raw.get("max_rain") else None]
        lines.append("Weather: " + ", ".join(x for x in w if x))
    if raw.get("recording_stops"):
        lines.append(f"Recording stops: {len(raw['recording_stops'])}")
    if raw.get("device_name"):
        lines.append(f"Device: {raw['device_name']}")
    return lines


def get_activity_details(external_id: str) -> str:
    """Everything about one activity, by its external_id: the planned workout and how it compared,
    the real intervals (from the effort, not the watch's laps) with distance / pace / HR / power each,
    what happened inside the session, a fitness test's result, energy, RPE, weather, zone times."""
    from core import session_analysis
    if session_analysis.stored(external_id) is None:   # an older activity: analysed now, once
        try:
            session_analysis.analyze(external_id)
        except Exception as e:
            logger.warning(f"Session analysis of {external_id} failed: {e}")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT name, type, start_time, raw_metrics, raw_payload, distance_m, moving_time_sec, avg_hr,
                       training_load, rpe, planned_name, planned_load, planned_moving_time_sec, planned_steps,
                       compliance_pct
                FROM activities WHERE external_id = %s;
            """, (external_id,))
            row = cur.fetchone()
            if not row:
                return f"No activity found with external_id='{external_id}'."

            raw = row.get("raw_metrics") or {}
            payload = row.get("raw_payload") or {}
            run = row["type"] in ("Run", "TrailRun", "VirtualRun")
            header = f"Detailed breakdown for '{row['name']}' ({row['type']}, {row['start_time'].strftime('%Y-%m-%d %H:%M')}):"
            lines = []
            if row.get("distance_m") and row.get("moving_time_sec"):
                lines.append(f"{row['distance_m'] / 1000:.2f} km in {_hms(row['moving_time_sec'])}"
                             + (f", {_pace_txt(row['moving_time_sec'] / row['distance_m'] * 1000)}" if run else ""))
            lines += _payload_lines(payload, row)
            if row["type"] in ("Run", "TrailRun", "VirtualRun", "Ride", "VirtualRide", "GravelRide",
                               "MountainBikeRide", "EBikeRide"):
                lines += _session_lines(external_id, run)
            if raw.get("interval_summary"):
                lines.append("Watch/Intervals.icu laps (may include auto 1 km splits): "
                             + "; ".join(_reformat_interval_summary(raw["interval_summary"])))
            if raw.get("icu_zone_times"):
                zones = ", ".join(f"{z['id']}={_format_duration(z['secs'])}" for z in raw["icu_zone_times"])
                lines.append(f"Power zone time: {zones}")
            if raw.get("icu_power_zones"):
                lines.append(f"Power zone boundaries (% of FTP): {raw['icu_power_zones']}")
            if raw.get("icu_hr_zone_times"):
                hr_zones = ", ".join(f"Z{i+1}={_format_duration(s)}" for i, s in enumerate(raw["icu_hr_zone_times"]))
                lines.append(f"HR zone time: {hr_zones}")
            if raw.get("icu_hr_zones"):
                lines.append(f"HR zone boundaries (bpm): {raw['icu_hr_zones']}")
            if raw.get("icu_sweet_spot_min") and raw.get("icu_sweet_spot_max"):
                lines.append(f"Sweet spot range: {raw['icu_sweet_spot_min']}-{raw['icu_sweet_spot_max']}% FTP")
            if raw.get("icu_hrr"):
                hrr = raw["icu_hrr"]
                lines.append(f"Heart rate recovery: {hrr.get('start_bpm')} -> {hrr.get('end_bpm')} bpm ({hrr.get('hrr')} bpm drop)")

            if not lines:
                return header + " No detailed interval/zone data is available for this activity."
            return header + "\n" + "\n".join(lines)
    except Exception as e:
        logger.error(f"Database error in get_activity_details: {e}", exc_info=True)
        return f"Database error: {str(e)}"
    finally:
        conn.close()


def get_best_efforts(sport: str, range_key: str = "all", top: int = 3) -> str:
    """The best power for 5 s - 2 h (ride) or fastest 400 m - marathon (run), top N each, in a window."""
    from core import bests
    try:
        rows = bests.best_efforts(sport, range_key, max(1, min(int(top or 3), 10)))
    except ValueError as e:
        return str(e)
    if not rows:
        return "No best efforts stored for that window."
    out = [f"Best {sport} efforts ({range_key}):"]
    for r in rows:
        v = f"{r['watts']} W" if sport == "ride" else f"{r['time']} ({r['pace']})"
        out.append(f"- {r['effort']} #{r['rank']}: {v} - {r['date']} '{r['activity']}' (id {r['external_id']})")
    return "\n".join(out)


def load_current_training_block(conn) -> dict:
    """Returns today's row from the rolling periodization plan (training_blocks),
    plus how much training load has actually been logged so far within that
    block's date range - so ai_coach can compare actual-so-far against the
    planned target, not just describe the plan in the abstract.
    """
    today = date.today()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT phase, start_date, end_date, target_weekly_load_min,
                   target_weekly_load_max, primary_focus, is_deload, notes AS why
            FROM training_blocks
            WHERE start_date <= %s AND end_date >= %s
            ORDER BY start_date DESC LIMIT 1;
        """, (today, today))
        row = cur.fetchone()
        if not row:
            return {}

        cur.execute("""
            SELECT COALESCE(SUM(training_load), 0) AS load_so_far
            FROM activities
            WHERE start_time::date >= %s AND start_time::date <= %s AND superseded_by IS NULL;
        """, (row["start_date"], today))
        load_so_far = cur.fetchone()["load_so_far"]

    block = _clean_row(dict(row))
    mode = get_focus()["mode"]
    block["primary_focus"] = adjust_focus_text(block["primary_focus"], block["is_deload"], mode, block["phase"])
    block["load_so_far_this_block"] = round(float(load_so_far), 1)
    block["days_left_this_week"] = (row["end_date"] - today).days + 1  # including today

    # Planned vs done sessions, so the coach can pick the key ones when the week runs short.
    from core.plan import week_block, week_done  # lazy: core.plan -> core.overview -> core.metrics
    planned = (week_block(row["start_date"]) or {}).get("sessions") or {}
    done, _ = week_done(row["start_date"])
    block["sessions_planned"] = {k: int(v) for k, v in planned.items() if v}
    block["sessions_done"] = {k: v for k, v in done.items() if v}
    block["sessions_remaining"] = {k: int(v) - done.get(k, 0) for k, v in planned.items() if int(v) > done.get(k, 0)}
    return block


def _safe_context(name: str, fn):
    try:
        return fn()
    except Exception as e:
        logger.warning(f"Context '{name}' unavailable: {e}")
        return None


def _plan_goal() -> str:
    """What the plan works towards: the next A (or B) race, else fitness + FTP."""
    from core.overview import cached  # lazy: core.overview imports this module
    from core.races import fetch_upcoming_races
    races = _safe_context("races", lambda: cached("races", 600, fetch_upcoming_races)) or []
    for prio in ("A", "B"):
        r = next((r for r in races if r.get("priority") == prio), None)
        if r:
            return (f"{prio} race {r['name']} on {r['date']} (in {r['days_until']} days) - the plan builds towards it "
                    "(race prep, taper, race week).")
    return GOAL_NO_RACE


def _intensity_distribution():
    from core.injury_checks import _load_data, intensity_distribution
    conn = get_connection()
    try:
        return intensity_distribution(_load_data(conn, date.today())["activities"], date.today())
    finally:
        conn.close()


def load_athlete_metrics() -> dict:
    """The single context dict fed to every coaching agent."""
    conn = get_connection()
    try:
        profile = load_athlete_profile(conn)
        wellness = load_latest_wellness(conn)
        recent_activities = load_recent_activities(conn, limit=5)
        current_block = load_current_training_block(conn)
        today = date.today()
        avail = _safe_context("availability", availability.context)
        sick = next((e for e in (avail or {}).get("entries", [])
                     if e["kind"] == "sick" and today.isoformat() in e["dates"]), None)
        sick_until = date.fromisoformat(sick["until"]) if sick else None
        illness_end = date.fromisoformat(avail["illness_ended"]) if avail and avail.get("illness_ended") else None
        back = return_status(training_days(conn, today - timedelta(days=60)), today, sick_until, illness_end)
        if current_block:
            current_block["goal"] = _plan_goal()

        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM activities WHERE superseded_by IS NULL;")
            total_activities = cur.fetchone()["n"]
            cur.execute("""
                SELECT MAX(moving_time_sec) AS m FROM activities WHERE superseded_by IS NULL;
            """)
            longest_sec = cur.fetchone()["m"]

        return {
            "current_date": date.today().isoformat(),
            "ftp": profile.get("ftp"),
            "eftp": profile.get("eftp"),
            "ftp_set": profile.get("ftp_set"),
            "ftp_source": profile.get("ftp_source"),  # "eftp" when there was no FTP test for over 8 weeks
            "ftp_updated": profile.get("ftp_updated"),
            "ftp_check": (ftp_drift(profile.get("ftp_set"), profile.get("eftp"), profile) or {}).get("message"),
            "max_hr": profile.get("max_hr"),
            "resting_hr_setting": profile.get("resting_hr"),
            "fthr": profile.get("fthr"),
            "athlete_weight": wellness.get("weight_kg") or profile.get("weight_kg"),
            "ctl": wellness.get("ctl"),
            "atl": wellness.get("atl"),
            "tsb": wellness.get("tsb"),
            "ramp_rate": wellness.get("ramp_rate"),
            "wellness": wellness,
            "training_focus": get_focus()["mode"],
            "current_training_block": current_block,
            "return_to_training": back,
            "availability": avail,
            "athlete_feedback": _safe_context("feedback", feedback_context),
            "intensity_distribution": _safe_context("intensity distribution", _intensity_distribution),
            "activities": recent_activities,
            "total_activities": total_activities or 0,
            "longest_activity_duration_hours": round(longest_sec / 3600, 2) if longest_sec else 0,
        }
    except Exception as e:
        logger.error(f"Error while loading athlete metrics: {e}", exc_info=True)
        return {"error": str(e)}
    finally:
        conn.close()
