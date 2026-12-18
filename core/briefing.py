"""
Telegram morning briefing: ONE message a day (2026-12-02).

Facts (readiness, HRV, load vs plan, warnings, race countdown) are computed
deterministically from the same overview the dashboard uses. Below them, "Today": the day's
locked plan (core/today.py) as the workouts that go to Intervals.icu (core/workouts.py) - the
same sessions, numbers and notes the dashboard, the next session and the coach use - with the
coach's one-line why. The bot puts the Push buttons under it and edits this same message when
the plan changes (today_section renders any version).
"""
import asyncio
import logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from core.api_log import trigger
from core.chat import ask_supervisor
from core.next_session import latest_decision, refresh as refresh_next_session, session_line, why_line
from core.overview import build_overview, clear_cache, query
from core import availability
from core.readiness import EMOJI as READINESS_EMOJI, current_readiness

logger = logging.getLogger("AI_COACH_V1.briefing")

LOCAL_TZ = "Europe/Bratislava"

# Only when there is no shared decision (no activities yet, or the coach couldn't decide one).
SUGGESTION_PROMPT = (
    "Morning briefing: recommend TODAY's session in at most 4 short lines - type, duration and "
    "intensity/targets (watts or HR), or rest - based on my current form, HRV, this week's plan and the "
    "injury check. No greeting, no preamble, no data recap."
)


def _form_label(tsb: float) -> str:
    if tsb > 25:
        return "transition"
    if tsb > 5:
        return "fresh"
    if tsb > -10:
        return "grey zone"
    if tsb > -30:
        return "optimal training"
    return "high risk"


def _readiness(ov: dict) -> tuple[str, str]:
    """(emoji, one-line verdict) - the same readiness the coach sees (core/readiness.py)."""
    r = current_readiness()
    text = r["verdict"]
    if r.get("sleep") and r["sleep"].get("note") and r["level"] != "red":
        text += f" ({r['sleep']['note']})"
    if r["running"]["rule"]:
        text += f". Running: {r['running']['rule']}"
    return READINESS_EMOJI[r["level"]], text


def _yesterday_activities() -> list[dict]:
    return query("""
        SELECT name, type, moving_time_sec, training_load FROM activities
        WHERE superseded_by IS NULL
          AND (start_time AT TIME ZONE %s)::date = (NOW() AT TIME ZONE %s)::date - 1
        ORDER BY start_time;
    """, (LOCAL_TZ, LOCAL_TZ))


def _hm(seconds) -> str:
    m = int(seconds or 0) // 60
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m}min"


def build_briefing_facts() -> str:
    """The deterministic part of the briefing, as Markdown."""
    clear_cache()  # always fresh numbers after the pre-briefing sync
    ov = build_overview()
    emoji, verdict = _readiness(ov)
    today = datetime.now(ZoneInfo(LOCAL_TZ)).date()
    lines = [f"☀️ **Good morning - {today:%A %d %b}**", f"{emoji} **{verdict}**", ""]

    f = ov.get("fitness")
    if f:
        lines.append(f"• Form **{f['tsb']:+.0f}** ({_form_label(f['tsb'])}) · Fitness {f['ctl']:.0f} "
                     f"({f['ctl_change_7d']:+.1f} in 7 days) · Fatigue {f['atl']:.0f}")
    hrv = ov.get("hrv")
    if hrv:
        lo, hi = hrv["baseline"] - hrv["sd"] / 2, hrv["baseline"] + hrv["sd"] / 2
        lines.append(f"• HRV last reading **{hrv['latest']:.0f} ms** · 7-day {hrv['avg7']:.0f} "
                     f"(your normal {lo:.0f}-{hi:.0f}) - {hrv['status']}")

    y = _yesterday_activities()
    if y:
        lines.append("• Yesterday: " + "; ".join(
            f"{a['name']} {_hm(a['moving_time_sec'])}" + (f" ({a['training_load']:.0f} TSS)" if a["training_load"] else "")
            for a in y))
    else:
        lines.append("• Yesterday: rest day")
    try:
        av = availability.context(today)
    except Exception as e:
        logger.warning(f"Availability unavailable: {e}")
        av = None
    if av and not av["today"].startswith("available"):
        lines.append(f"• Today: **{av['today']}** - next training day {date.fromisoformat(av['next_training_day']):%a %d %b}")
    for e in (av or {}).get("entries", []):
        if e["kind"] == "planned":
            if e["from"] == today.isoformat():
                continue          # today's session is in "Today" below, with the day's readiness applied
            lines.append(f"• Planned {date.fromisoformat(e['from']):%a %d %b}: {e['session']}")
        elif e["from"] > today.isoformat():
            lines.append(f"• Coming up: {e['meaning']} {date.fromisoformat(e['from']):%a %d %b}"
                         + (f" - {date.fromisoformat(e['until']):%a %d %b}" if e["until"] != e["from"] else "")
                         + (f" (max {e['max_minutes']} min)" if e.get("max_minutes") else ""))

    block, week = ov.get("block"), ov["week"]
    if block:
        lo, hi = block["target_weekly_load_min"], block["target_weekly_load_max"]
        done = block["load_so_far_this_block"]
        end = date.fromisoformat(block["end_date"])
        days_left = (end - today).days + 1
        if done < lo and lo - done > days_left * hi / 4:
            # Needs almost twice an average day's load on every day left: don't chase it - the coach
            # keeps the key sessions instead (agents/ai_coach.py rule 10).
            status = f"{lo - done:.0f} TSS short - key sessions only, don't chase the load"
        elif done < lo:
            status = f"{lo - done:.0f}-{hi - done:.0f} TSS to go"
        elif done <= hi:
            status = f"in range, {hi - done:.0f} TSS left before the cap"
        else:
            status = f"**{done - hi:.0f} TSS over the plan**"
        lines.append(f"• {block['phase']}{' (deload)' if block['is_deload'] else ''} week: {done:.0f} / {lo:.0f}-{hi:.0f} TSS, "
                     f"{days_left} day{'s' if days_left != 1 else ''} left - {status}")
    else:
        lines.append(f"• This week: {week['load']:.0f} TSS, {week['hours']:.1f} h")

    inj = ov.get("injury")
    drift = (ov.get("athlete") or {}).get("ftp_drift")
    drift_warning = drift and drift["status"] != "ok"
    if (inj and inj.get("top")) or drift_warning:
        lines.append("")
        lines.append("⚠️ **Watch**")
        if drift_warning:
            lines.append(f"• FTP check: {drift['message']}")
        for item in (inj or {}).get("top", []):
            lines.append(f"• {item['title']}")
            if "without a recovery week" in item["title"]:
                lines.append("  → a deload week (~50-60% load) is due - consider planning it now")

    race = ov.get("next_race")
    if race:
        extra = f", predicted {race['predicted_hours']:.1f} h" if race.get("predicted_hours") else ""
        lines.append("")
        lines.append(f"🏁 **{race['name']}** ({race['priority']} race) in **{race['days_until']} days**{extra}")
    return "\n".join(lines)


async def build_briefing() -> str:
    # DB queries + race/weather lookups are blocking - keep them off the bot's event loop.
    with trigger("briefing"):
        facts = await asyncio.to_thread(build_briefing_facts)
    try:
        await asyncio.to_thread(refresh_next_session, True)
        decision = await asyncio.to_thread(latest_decision)
    except Exception as e:
        logger.error(f"Morning next-session refresh failed: {e}", exc_info=True)
        decision = None
    if decision:
        why = why_line(decision["decision"])
        return f"{facts}\n\n🎯 **Next session**\n{session_line(decision['decision'])}" + (f"\n_{why}_" if why else "")
    try:
        with trigger("briefing"):
            _, suggestion = await ask_supervisor(SUGGESTION_PROMPT, agent="ai_coach")
    except Exception as e:
        logger.error(f"Briefing suggestion failed: {e}", exc_info=True)
        suggestion = "_(The coach couldn't be reached for today's suggestion.)_"
    return f"{facts}\n\n🎯 **Today**\n{suggestion.strip()}"


# --- "Today": the locked plan as workouts ---

SPORT_EMOJI = {"ride": "🚴", "run": "🏃", "gym": "🏋️"}
STATUS_MARK = {"pushed": "✅ on Intervals.icu", "queued": "⏳ goes to Intervals.icu now", "skipped": "✖ skipped"}
MAX_MESSAGE = 3900   # Telegram's limit is 4096


def _workout_block(w: dict, steps: bool = True) -> str:
    name = w["name"].replace(" (AI coach)", "")
    mins = f" · {w['moving_time_sec'] // 60} min" if w.get("moving_time_sec") else ""
    mark = STATUS_MARK.get(w["status"], "")
    if w.get("changed"):
        mark = "✏️ changed - tap Update to send it to Intervals.icu"
    if w.get("done"):
        mark = "✅ done"
    elif not w.get("in_plan", True):
        mark = "⚠️ on Intervals.icu but no longer in today's plan"
    head = f"{SPORT_EMOJI.get(w['sport'], '•')} **{name}**{mins}" + (f" - {mark}" if mark else "")
    if not steps:
        return head
    return f"{head}\n```\n{w['description'].strip()}\n```"


def _weather_line(day: dict, w: dict) -> str | None:
    """Outside or on the trainer, when, what to wear (core/training_weather.py) - next to the session,
    never in it, so a new forecast doesn't change the locked plan."""
    if w.get("sport") not in ("ride", "run") or w.get("kind") in ("ftp_test", "run_test") or w.get("done"):
        return None
    try:
        from core import training_weather
        o = training_weather.outlook(date.fromisoformat(day["date"]), w["sport"],
                                     round((w.get("moving_time_sec") or 3600) / 60))
        return o and o["text"]
    except Exception as e:
        logger.warning(f"Weather line unavailable: {e}")
        return None


def today_section(plan: dict | None, day: dict, why: str | None = None, steps: bool = True) -> str:
    """Markdown for today's sessions: `plan` is the locked plan (None = provisional, before the
    morning check), `day` is core/workouts.for_day(today)."""
    head = "🎯 **Today**"
    if plan and plan["version"] > 1:
        last = plan["history"][-1]
        head += f" - updated {last['at'][11:16]} (v{plan['version']}): {last['reason']}"
    elif plan and plan.get("evening"):
        head += " - as sent last evening" + (", confirmed this morning" if plan.get("morning") and not plan.get("proposal")
                                              else "")
        if plan.get("kept"):
            head += f" (kept as planned at {plan['kept']['level']})"
    elif not plan:
        head += " (provisional - final after the morning check)"
    ws = [w for w in day.get("workouts", []) if w.get("in_plan", True) or w.get("status") == "pushed"]
    lines = [head]
    if not ws:
        status = (plan or {}).get("status") or day.get("status") or "rest"
        lines.append("Rest day." if status in ("available", "rest", "done") else f"No training today ({status}).")
    for w in ws:
        lines.append("")
        lines.append(_workout_block(w, steps))
        if (weather := _weather_line(day, w)):
            lines.append(weather)
    if plan and plan.get("proposal"):
        p = plan["proposal"]
        now = {(x["kind"], x["detail"]) for x in plan["sessions"]}
        shorter = [x for x in p["sessions"] if (x["kind"], x["detail"]) not in now]
        lines += ["", f"🟠 **Readiness is amber** ({p['verdict']}). Shorter version:"]
        from core.schedule import session_text
        lines += [f"• {session_text(x)}" for x in shorter] or [f"• {p['proposed']}"]
        lines.append("*Shorten it, or keep it as planned? (buttons below)*")
    why = why or (plan or {}).get("why")
    if why:
        lines += ["", f"*{why}*"]
    if plan and plan.get("missing"):
        at = (plan.get("morning") or {}).get("at") or plan["decided_at"]
        lines += ["", f"*{'Checked' if plan.get('evening') else 'Decided'} at {at[11:16]} without {', '.join(plan['missing'])}.*"]
    return "\n".join(lines)


def morning_message(facts: str, plan: dict | None, day: dict, why: str | None = None) -> str:
    """The whole morning message, steps left out if it would be too long for Telegram."""
    text = f"{facts}\n\n{today_section(plan, day, why)}"
    if len(text) > MAX_MESSAGE:
        text = f"{facts}\n\n{today_section(plan, day, why, steps=False)}\n\n*Steps: /workout*"
    return text

