"""
Agent tools shared between specialists (ai_coach, athlete_twin, racing_strategy), so they read
history and run simulations through exactly the same code.
"""
import json
from typing import Literal, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from core.history_query import SCHEMA_GUIDE, query_database
from core.history_stats import (
    GROUP_BYS, SPORT_FILTERS, WELLNESS_METRICS,
    fitness_gain_windows, race_history, training_summary, wellness_summary,
)
from core.chat_log import search as search_chat_log
from core.metrics import (
    get_activity_details, get_best_efforts, get_historical_wellness_data, search_historical_activities,
)
from core.pacing import analyze_power_pacing
from core.simulators import project_training_load, estimate_ride_time
from core.races import list_upcoming_races
from core.schedule import GYM_KINDS as GYM_KIND_NAMES, PIN_KINDS
from core.race_planner import build_race_plan, review_race

class HistoricalSearchArgs(BaseModel):
    sport_type: str = Field("", description="Activity type to match, e.g. 'Run', 'Ride' (matches VirtualRide, "
                                            "GravelRide too), 'Swim', 'Weight'. Empty = every type.")
    min_distance_meters: float = Field(0, description="Only activities at least this long, in metres.")
    start_date: Optional[str] = Field(None, description="First day, YYYY-MM-DD.")
    end_date: Optional[str] = Field(None, description="Last day, YYYY-MM-DD.")
    name_contains: Optional[str] = Field(None, description="Text in the activity's name or its planned workout's "
                                                           "name, e.g. 'marathon', 'CS test', 'durability'.")
    races_only: bool = Field(False, description="Only races: the race flag or a race-like name (marathon, race, "
                                                "half, parkrun ...).")
    sort: Literal["date", "distance", "duration", "load", "pace", "power"] = Field(
        "date", description="Order: newest, longest, longest in time, highest load, fastest pace, highest power.")
    limit: int = Field(10, description="How many to list (1-50).")


historical_tool = StructuredTool.from_function(
    func=search_historical_activities,
    name="search_historical_activities",
    args_schema=HistoricalSearchArgs,
    description=(
        "Search the athlete's whole activity history (since 2011) by sport, distance, dates, name, races. Each "
        "match comes with name, date, distance, moving time, pace (runs), HR, power, load vs planned, RPE and its "
        "external_id - use get_activity_details on that id for the intervals. E.g. the marathon: sport_type='Run', "
        "races_only=True; the longest rides: sport_type='Ride', sort='distance'."
    ),
)

activity_details_tool = StructuredTool.from_function(
    func=get_activity_details,
    name="get_activity_details",
    description=(
        "Everything about one activity, given its external_id (from the `activities` list in metrics_context or "
        "search_historical_activities): the planned workout and its steps, planned vs done load and compliance, "
        "the REAL intervals (found from the effort - speed/power/HR - laid over the planned workout, not the "
        "watch's laps or auto 1 km splits) with distance, pace, HR, power, NP and cadence each, kJ before the "
        "main effort, decoupling of the steady part, HR drift and fade across reps, a fitness test's result and "
        "why it was or wasn't usable, energy (kJ, kJ above FTP, W' depletion, carbs), RPE and feel, running "
        "cadence/stride/GAP, weather, zone times. Call it whenever the athlete asks how a session, an interval "
        "or a test went."
    ),
)


class BestEffortsArgs(BaseModel):
    sport: Literal["ride", "run"] = Field(description="ride = best power, run = fastest times.")
    range_key: Literal["7d", "1m", "6m", "12m", "all"] = Field("all", description="The window.")
    top: int = Field(3, description="How many per duration/distance (1-10).")


best_efforts_tool = StructuredTool.from_function(
    func=get_best_efforts,
    name="get_best_efforts",
    args_schema=BestEffortsArgs,
    description=(
        "The athlete's best efforts with the activity and date of each: peak power for 5 s, 15 s, 30 s, 1, 3, 5, 8, "
        "10, 20, 30 min, 1 h, 2 h (ride) or fastest 400 m, 1 km, mile, 3k, 5k, 10k, 15k, half, 30k, marathon "
        "(run; best stretch inside any run, like Strava's best efforts). Use it for 'what is my best 1-min "
        "power', 'my fastest 5k this year', PR comparisons. Very old runs can carry GPS glitches."
    ),
)


class ChatSearchArgs(BaseModel):
    text: str = Field("", description="Words that must all appear in the question or the answer, e.g. 'CS test'.")
    start_date: Optional[str] = Field(None, description="First day, YYYY-MM-DD.")
    end_date: Optional[str] = Field(None, description="Last day, YYYY-MM-DD.")
    limit: int = Field(8, description="How many turns (1-15), newest first.")


chat_history_tool = StructuredTool.from_function(
    func=search_chat_log,
    name="search_past_conversations",
    args_schema=ChatSearchArgs,
    description=(
        "Search every past chat turn with the athlete (Telegram and dashboard; kept since 2026-12-19) - what they "
        "asked and what the coach answered. Use it when the athlete refers to an earlier conversation ('as I told "
        "you', 'what did you say about ...', 'last week you suggested ...') beyond the recent messages you see."
    ),
)


class HistoricalWellnessArgs(BaseModel):
    start_date: str = Field(description="The start date for the historical data query.", json_schema_extra={"format": "YYYY-MM-DD"})
    end_date: str = Field(description="The end date for the historical data query.", json_schema_extra={"format": "YYYY-MM-DD"})


historical_wellness_tool = StructuredTool.from_function(
    func=get_historical_wellness_data,
    name="get_historical_wellness_trend",
    description=(
        "Fetch historical daily wellness metrics (HRV, resting HR, sleep, CTL/ATL/TSB) over a specific date "
        "range to analyze seasonal trends or past baselines."
    ),
    args_schema=HistoricalWellnessArgs,
)

def _as_json(fn):
    """Calculator results go back to the model as JSON; bad input becomes a readable error."""
    def run(**kwargs) -> str:
        try:
            return json.dumps(fn(**kwargs), default=str)
        except ValueError as e:
            return json.dumps({"error": str(e)})
    return run


_DATE = "YYYY-MM-DD"
_GROUP_BY = f"Series granularity: one of {list(GROUP_BYS)} (coarsened automatically for long periods)."
_SPORT = f"One of {sorted(SPORT_FILTERS)}."


class WellnessSummaryArgs(BaseModel):
    metrics: list[str] = Field(description=f"Metrics to summarise, any of: {sorted(WELLNESS_METRICS)}.")
    start_date: str = Field(description=f"Period start ({_DATE}).")
    end_date: str = Field(description=f"Period end ({_DATE}).")
    group_by: str = Field("week", description=_GROUP_BY)
    compare_start_date: str | None = Field(None, description=f"Optional comparison period start ({_DATE}).")
    compare_end_date: str | None = Field(None, description=f"Optional comparison period end ({_DATE}).")


wellness_summary_tool = StructuredTool.from_function(
    func=_as_json(wellness_summary),
    name="wellness_summary",
    description=(
        "Locally computed statistics for daily wellness/fitness metrics (HRV, resting HR, sleep and sleep stages, "
        "Body Battery, stress, respiration, SpO2, intensity minutes, CTL, ATL, TSB, ramp rate, weight, steps) over a period: data coverage, mean, median, SD, min/max with dates, first vs "
        "last 7 days, trend per week, a weekly/monthly series, and optionally the same stats for a comparison "
        "period with the difference. Use for any trend, baseline or 'compared to last year' question."
    ),
    args_schema=WellnessSummaryArgs,
)


class TrainingSummaryArgs(BaseModel):
    start_date: str = Field(description=f"Period start ({_DATE}).")
    end_date: str = Field(description=f"Period end ({_DATE}).")
    group_by: str = Field("month", description=_GROUP_BY)
    sport: str = Field("all", description=_SPORT)


training_summary_tool = StructuredTool.from_function(
    func=_as_json(training_summary),
    name="training_summary",
    description=(
        "Locally computed training totals for a period and per week/month/year: activities, hours, km, TSS, hours "
        "per sport, workout-type mix (steady endurance Z2 / steady tempo / steady sweet spot-threshold = "
        "continuous efforts with variability index <= 1.05; variable endurance, intervals / hard variable, "
        "race / threshold+, strength, HR-based classes without power) and CTL at start/end and its change."
    ),
    args_schema=TrainingSummaryArgs,
)


class FitnessGainArgs(BaseModel):
    start_date: str = Field(description=f"Period to search ({_DATE}).")
    end_date: str = Field(description=f"Period end ({_DATE}).")
    window_days: int = Field(28, description="Length of each window in days (7-120).")
    top: int = Field(3, description="How many non-overlapping windows to return (1-5).")
    sport: str = Field("all", description=f"Which training to break down in each window. {_SPORT}")


fitness_gain_tool = StructuredTool.from_function(
    func=_as_json(fitness_gain_windows),
    name="fitness_gain_windows",
    description=(
        "Finds the windows in a period where CTL (fitness) rose the most and returns the training done in each "
        "(hours, TSS, sport and workout-type mix), plus CTL start/end/peak and the whole period's training. Use "
        "for 'what boosted / built my fitness' questions."
    ),
    args_schema=FitnessGainArgs,
)


class RaceHistoryArgs(BaseModel):
    before_date: str | None = Field(None, description=f"Only races before this date ({_DATE}); use for paging back.")
    after_date: str | None = Field(None, description=f"Only races after this date ({_DATE}).")
    limit: int = Field(5, description="Races per call, newest first (1-10).")
    include_pacing: bool = Field(True, description="Add the power pacing analysis (quarters, fade verdict) per race.")


race_history_tool = StructuredTool.from_function(
    func=_as_json(race_history),
    name="race_history",
    description=(
        "Past races newest first (Intervals.icu race flag or race-like names) with duration, distance, elevation, "
        "NP, IF, TSS, HR decoupling and - with include_pacing - the locally computed power pacing per race "
        "(NP per quarter, verdict held / faded / finished stronger). For 'last race where...' questions, page "
        "back with before_date until a race matches."
    ),
    args_schema=RaceHistoryArgs,
)


class QueryDatabaseArgs(BaseModel):
    sql: str = Field(description="One PostgreSQL SELECT (or WITH ... SELECT) statement, without a trailing ';'.")


query_database_tool = StructuredTool.from_function(
    func=query_database,
    name="query_database",
    description=(
        "LAST RESORT for lookups the other history tools don't cover (records, 'when did I last...', a specific "
        "filter): run one read-only SQL SELECT against the athlete's full local history and get the rows back as "
        "JSON (max 200 rows). Do every calculation INSIDE the SQL (AVG, SUM, COUNT, MIN/MAX, differences, "
        "ROUND(x::numeric, 1)) so the database computes it - never compute numbers yourself from returned rows. "
        "On an SQL error, read the message, fix the query and call again.\n\n" + SCHEMA_GUIDE
    ),
    args_schema=QueryDatabaseArgs,
)


class PowerPacingArgs(BaseModel):
    external_ids: list[str] = Field(description="Up to 10 activity external_ids (e.g. 'i123456789') to analyse.")


power_pacing_tool = StructuredTool.from_function(
    func=lambda external_ids: json.dumps(analyze_power_pacing(external_ids)),
    name="analyze_power_pacing",
    description=(
        "Power pacing / fade check from the second-by-second power stream: normalized power for each quarter of "
        "the activity, NP of the last 10%, the last quarter vs the strongest earlier quarter in %, and a verdict "
        "(held / faded below -5% / finished stronger above +5%). A `note` flags recordings that include a "
        "warm-up or the ride to the start. Use for 'did my power drop before the end', pacing, or 'last race where "
        "I held my power' - find candidate activities with query_database first, then pass their external_ids "
        "(newest first, up to 10 per call)."
    ),
    args_schema=PowerPacingArgs,
)

training_load_projection_tool = StructuredTool.from_function(
    func=project_training_load,
    name="project_training_load",
    description=(
        "Projects CTL (fitness), ATL (fatigue) and TSB (form) forward from the athlete's latest real "
        "values for a planned weekly TSS schedule. Use for ANY question about future fitness/fatigue/form: "
        "build blocks, tapers, race-day freshness, missed weeks (TSS 0), 'where will my CTL be if...'. "
        "Also reports the athlete's actual average weekly TSS over the last 4 weeks, a good baseline for "
        "'at my current load' scenarios."
    ),
)

ride_time_tool = StructuredTool.from_function(
    func=estimate_ride_time,
    name="estimate_ride_time",
    description=(
        "Physics-based estimate of time and speed for a climb or ride segment at a steady power "
        "(watts or % of FTP), given distance and average gradient. Use for ANY climb-time, segment-time, "
        "speed or W/kg 'what if I weighed/produced X' question - call once per scenario to compare."
    ),
)

upcoming_races_tool = StructuredTool.from_function(
    func=list_upcoming_races,
    name="list_upcoming_races",
    description=(
        "Lists the athlete's upcoming races from their Intervals.icu calendar (Race A/B/C events) with id, date, "
        "priority, type, distance, elevation, location, goal and which details are missing. Call this first for "
        "any race question unless the athlete gave all race details in the message."
    ),
)

race_plan_tool = StructuredTool.from_function(
    func=build_race_plan,
    name="build_race_plan",
    description=(
        "Computes the complete race plan data for one race: predicted time, pacing targets per terrain (power, HR, "
        "RPE), fuelling (carbs, fluid, sodium, caffeine for this athlete), taper with projected race-morning form, "
        "race-week schedule, weather, and past races for reference. Pass race_id from list_upcoming_races, and/or "
        "the race details directly (distance_km, elevation_m, race_type, race_date, priority, location, goal)."
    ),
)

race_review_tool = StructuredTool.from_function(
    func=review_race,
    name="review_race",
    description=(
        "Post-race analysis of a completed race (activity external_id like 'i123456789', or a date YYYY-MM-DD): "
        "intensity vs what is sustainable for the duration, HR vs LTHR, fade (decoupling), zones, W' use, "
        "fuelling and heat."
    ),
)


# What a pinned session's `kind` means (core/schedule.make_parts): the plan counts the day by kind.
KINDS_DOC = ("Kind of the main session - what the plan counts it as: bike_q (a hard ride: sweet spot, threshold, "
             "VO2max, tempo, hills), long_ride, ride (easy), run_q (a hard run), long_run, run (easy), ftp_test (any "
             "FTP test: ramp, 20 min), run_test (CS / 5k test), gym_legs (heavy legs), gym_upper (upper body, full "
             "body or light gym), gym_core (core + mobility).")


def build_propose_session_tool(turn_id: str) -> StructuredTool:
    """Tool for ai_coach in a live chat turn only (not the briefing or automatic decisions):
    drafts a change to the next session. It changes nothing by itself - the athlete gets
    Apply/Discard buttons, and only Apply pins it to its day (core/next_session.py)."""
    from core.next_session import ProposalError, propose

    from core.schedule import make_parts, parts_label

    class ProposeArgs(BaseModel):
        session: str = Field(description="The main session in one line: sport, duration and intensity/targets "
                                          "(watts for rides, HR or feel for runs) - the FULL session, no readiness "
                                          "trims. A rest day isn't a session: use record_availability (unavailable).")
        kind: Literal[PIN_KINDS] = Field(description=KINDS_DOC)
        why: str = Field(description="One short reason, e.g. 'Swapped the run for a ride at the athlete's request'.")
        addon: Optional[str] = Field(None, description="Only when the day has a second session (always gym), in "
                                                        "one line, e.g. 'Light full-body strength 30 min, 2 sets'.")
        addon_kind: Optional[Literal[GYM_KIND_NAMES]] = Field(None, description="The add-on's kind.")

    def propose_next_session_change(session: str, kind: str, why: str, addon: Optional[str] = None,
                                    addon_kind: Optional[str] = None) -> str:
        try:
            parts = make_parts(session, kind, addon, addon_kind)
            p = propose(turn_id, session, why, parts=parts)
        except ValueError as e:
            return f"Could not propose the change: {e}. Fix the kind or the add-on and call again."
        except ProposalError as e:
            return f"Could not propose the change: {e}"
        return (f"Proposal #{p['id']} saved as PENDING, planned as: {parts_label(parts)}. Nothing has changed yet: the athlete now sees Apply / "
                "Discard buttons under your reply, and only Apply makes it the session of the next training day "
                "everywhere (plan, workouts, briefing). Tell them that in one short line - do not claim the plan is "
                "already updated.")

    return StructuredTool.from_function(
        func=propose_next_session_change,
        name="propose_next_session_change",
        args_schema=ProposeArgs,
        description=(
            "Draft a change to the athlete's next session (`next_session_decided`) for them to approve. "
            "Call it ONLY when the athlete explicitly asks to update, save, change or swap their planned/next "
            "session (e.g. 'update my plan', 'save that', 'swap today's run for the ride we discussed'). NEVER "
            "call it on your own initiative, and never just because you suggested a different session - then "
            "offer it instead ('want me to make that your next session?'). For a specific date use `plan_session`. "
            "Give the main session's `kind` (the plan counts it by kind, not by its words) and a gym add-on "
            "separately in `addon`. Never drop or move another session (e.g. the gym) unless the athlete asked "
            "for exactly that."
        ),
    )


def _replan():
    """Recompute this week's plan and the next session in the background (the reply goes on)."""
    import logging
    import threading

    from core.next_session import replan

    def work():
        try:
            replan()
        except Exception:
            logging.getLogger("AI_COACH_V1.tools").error("Re-plan after a chat change failed", exc_info=True)
    threading.Thread(target=work, daemon=True).start()


def build_push_tools() -> list[StructuredTool]:
    """Tools for ai_coach in a live chat turn: start or stop a push experiment (core/push.py) - more
    than the plan for a few days, checked daily against readiness and the injury checks. Saved straight
    away, it is the athlete's own call; the plan itself doesn't change."""
    from typing import Literal

    from core import push
    from core.metrics import load_athlete_metrics

    class StartArgs(BaseModel):
        kind: Literal["volume", "intensity", "both"] = Field(description=(
            "volume: more easy time. intensity: a bigger main set in the planned quality session. both: the "
            "athlete wants more of everything. Use what they asked for; 'volume' if they didn't say."))
        days: int = Field(push.DEFAULT_DAYS, description=f"How long, at most {push.MAX_DAYS} days. It ends by itself.")
        note: str = Field("", description="The athlete's reason in a few words, e.g. 'feeling fresh, more time this week'.")

    def start_push(kind: str, days: int = push.DEFAULT_DAYS, note: str = "") -> str:
        back = load_athlete_metrics().get("return_to_training")
        try:
            s = push.start(kind, days, note, back)
        except push.PushError as e:
            return f"Not started. {e} Tell the athlete why, in one line."
        _replan()
        return (f"Push started: {s['kind']}, level {s['level']}, until {s['until']}. Up to {s['week_ceiling']} TSS this "
                f"week instead of {s['plan_target_max']}, {s['room_left_this_week']} left. The plan is unchanged and the "
                "next session is being recomputed. Confirm in one line, and ask them to rate how the sessions feel.")

    def stop_push(felt_too_much: bool = False) -> str:
        back = load_athlete_metrics().get("return_to_training")
        try:
            e = push.stop(felt_too_much, back)
        except push.PushError as err:
            return str(err)
        _replan()
        return (f"Push ended: {e['load']} TSS against {e['plan_load']} planned, result {e['result']}. Back to the plan, "
                "next session being recomputed. Tell the athlete in one line.")

    return [
        StructuredTool.from_function(
            func=start_push, name="start_push", args_schema=StartArgs,
            description=(
                "Start a push experiment when the athlete says they can do more ('I feel I can do more', 'push me this "
                "week', 'let's try more volume') or agrees to your offer. Never on your own initiative. It refuses, "
                "with the reasons, when readiness or the injury checks object."),
        ),
        StructuredTool.from_function(
            func=stop_push, name="stop_push",
            description=(
                "End the running push when the athlete asks ('back to the plan', 'that was too much'). "
                "felt_too_much=true when they say it was too much or they feel worn down or sore."),
        ),
    ]


def build_availability_tools(turn_id: str | None = None) -> list[StructuredTool]:
    """Tools for ai_coach in a live chat turn: save what the athlete says about days they
    can't train or can only train briefly (core/availability.py). Saved straight away - it is
    the athlete's own statement - then the plan and the next session are recomputed."""
    from datetime import date, timedelta
    from typing import Literal, Optional

    from core import availability

    class RecordArgs(BaseModel):
        kind: Literal["sick", "away", "unavailable", "limited", "restricted"] = Field(description=(
            "sick: ill, no training. away: travelling / away, no training. unavailable: at home but no time "
            "to train. limited: can train, but only up to max_minutes per day. restricted: can train, but some "
            "sports aren't possible (no bike, no gym access) - list them in `without`. A restriction sits beside "
            "the other kinds: a day can be limited AND without the bike (two calls)."))
        start_date: str = Field(description="First day, YYYY-MM-DD (usually today: metrics_context.current_date).")
        days: int = Field(description="How many consecutive days, counting start_date (\"3 days\" from today = "
                                      "today and the next 2 dates).")
        max_minutes: Optional[int] = Field(None, description="Only for limited: the most training time per day.")
        without: Optional[list[Literal["ride", "run", "gym"]]] = Field(None, description=(
            "Only for restricted: the sports NOT possible, e.g. [\"ride\"] for 'no bike', [\"gym\"] for "
            "'no gym access'. The plan moves those sessions to other days or drops them; the rest stays."))
        note: str = Field("", description="The athlete's reason in a few words, e.g. 'flu', 'work trip to Vienna'.")

    def record_availability(kind: str, start_date: str, days: int, max_minutes: Optional[int] = None,
                            note: str = "", without: Optional[list[str]] = None) -> str:
        start = date.fromisoformat(start_date)
        dropped = [p for d in range(days) if kind in availability.NO_TRAINING
                   and (p := availability.planned_session(start + timedelta(days=d)))]
        try:
            e = availability.add(kind, start, days, max_minutes, note, without=without)
        except ValueError as err:
            return f"Not saved: {err}"
        _replan()
        resume = date.fromisoformat(e["dates"][-1]) + timedelta(days=1)
        what = availability.KINDS[kind] + (f" (at most {max_minutes} min a day)" if kind == "limited" else "") + (
            f" (without: {', '.join(e['without'])}; the plan places only the other sports there)"
            if kind == "restricted" else "")
        return (f"Saved as {what} on exactly these dates: {', '.join(e['dates'])} (entry {e['id']}). "
                + (f"Normal training resumes automatically on {resume.isoformat()}. " if kind != "limited" else "")
                + "The week's targets and the next session are being recomputed. Confirm the exact dates to the "
                "athlete in one line and say they can correct them."
                + ("".join(f" This removed the session planned on {p['dates'][0]} ({p['session']}) - tell the athlete "
                           "and offer to pin it to another day." for p in dropped)))

    class PlanArgs(BaseModel):
        day: str = Field(description="The date the session is pinned to, YYYY-MM-DD.")
        session: str = Field(description="One line: sport, duration and intensity/targets (watts for rides, HR or feel "
                                          "for runs), e.g. 'Long endurance ride 3 h Zone 2 (157-211 W)'. The FULL "
                                          "session as planned: no readiness trims ('~20% lighter', 'trimmed', one rep "
                                          "fewer) - readiness is applied in code on the day itself, except to a change for TODAY: "
                                          "once applied, that one is done as written (no amber trim on top).")
        kind: Literal[PIN_KINDS] = Field(description=KINDS_DOC)
        addon: Optional[str] = Field(None, description="Only when the day has a second session (always gym), in "
                                                        "one line, e.g. 'Light full-body strength 30 min, 2 sets, "
                                                        "nothing heavy'. Not part of `session`.")
        addon_kind: Optional[Literal[GYM_KIND_NAMES]] = Field(None, description="The add-on's kind.")
        note: str = Field("", description="Why, in a few words, e.g. 'moved from Tuesday - swapped with the intervals'.")

    def plan_session(day: str, session: str, kind: str, addon: Optional[str] = None,
                     addon_kind: Optional[str] = None, note: str = "") -> str:
        from core.next_session import ProposalError, propose
        if not turn_id:
            return "Not saved: moving sessions needs a live chat."
        d = date.fromisoformat(day)
        if availability.day_status(d) and availability.day_status(d)["kind"] in availability.NO_TRAINING:
            return f"Not saved: {day} is saved as a no-training day - cancel that first."
        from core.schedule import make_parts, parts_label
        try:
            parts = make_parts(session, kind, addon, addon_kind)
            p = propose(turn_id, session, note, day=d, note=note, parts=parts)
        except ValueError as err:
            return f"Not saved: {err}. Fix the kind or the add-on and call again."
        except ProposalError as err:
            return f"Not saved: {err}"
        return (f"Proposal #{p['id']} for {day} saved as PENDING: {p['session']}. Planned as: {parts_label(parts)} - "
                "if that isn't what you meant, call again with the right kind. Nothing has changed yet - the athlete "
                "sees Apply / Discard under your reply (all days of this conversation together); Apply pins it to "
                "that day, and readiness is applied on the day itself - except for a change to TODAY, which is "
                "done as written once applied (the athlete's call: no amber trim on top, the warm-up test stays; "
                "this is how the athlete overrides today's trim, e.g. 2x10 back to 3x10). Tell them that in one short line, with the "
                "date(s); don't claim it's already planned.")

    def cancel_availability(entry_id: Optional[str] = None, from_date: Optional[str] = None) -> str:
        changed = availability.cancel(entry_id, date.fromisoformat(from_date) if from_date else None)
        if not changed:
            return "Nothing to cancel - no matching saved dates from that day on."
        _replan()
        return (f"Cancelled from {from_date or date.today().isoformat()}: "
                + "; ".join(f"{e['kind']} (entry {e['id']})" for e in changed)
                + ". Normal training applies from then; the plan and next session are being recomputed.")

    return [
        StructuredTool.from_function(
            func=record_availability, name="record_availability", args_schema=RecordArgs,
            description=(
                "Save days the athlete can't train or can only train briefly - call it as soon as they say so "
                "('I'm sick, no training for 3 days', 'I'm away until Sunday', 'next 4 days I can't train', "
                "'I only have 40 min today, can I do a shorter version?', 'no bike from the 27th to the 3rd, only "
                "running' -> restricted without [\"ride\"]). Work out the exact dates from "
                "metrics_context.current_date: 'N days' starts today unless they say otherwise ('from tomorrow', "
                "'next Tuesday'); 'until Sunday' includes Sunday. A new entry replaces the same dates of older ones."),
        ),
        StructuredTool.from_function(
            func=plan_session, name="plan_session", args_schema=PlanArgs,
            description=(
                "Propose a session for a date when the athlete moves, swaps or changes training on a day ('do the "
                "long ride Saturday instead of Tuesday and the intervals on Tuesday', 'move tomorrow's run to Friday', "
                "'push the 2x10 version today'). One call per date - a swap is two calls; the athlete approves them "
                "together with Apply. Only when the athlete asks for it or agrees to it, and only the sessions they "
                "named: never drop or move another session (e.g. the gym) on your own. Write the FULL session (no "
                "readiness trims). A day already saved as no-training can't get a session (cancel that first). "
                "Applied, it replaces an earlier planned session on the same date."),
        ),
        StructuredTool.from_function(
            func=cancel_availability, name="cancel_availability",
            description=(
                "End saved availability early when the athlete says so ('I'm better', 'the trip is cancelled', "
                "'I do have time after all'), or drop a pinned session ('forget the Saturday plan'). entry_id from "
                "metrics_context.availability.entries (omit to end every current entry); from_date YYYY-MM-DD, "
                "default today. Dates before from_date are kept."),
        ),
    ]
