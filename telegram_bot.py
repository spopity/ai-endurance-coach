"""
Telegram front-end for the agent graph. Uses long polling, so nothing on the
LAN has to be exposed - the bot dials out to Telegram.

Only user IDs listed in TELEGRAM_ALLOWED_USER_IDS (comma-separated) get a
response; everyone else is logged and ignored, since replies contain personal
health data and every query costs model time.

Run as its own process (deploy/ai-coach-telegram.service) so a bot crash or
restart never takes the web UI down with it.
"""
import asyncio
import logging
import os
import re
import secrets
import time
from contextvars import ContextVar
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram import Message
from telegram.ext import ExtBot
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, PicklePersistence, filters,
)

from core.briefing import build_briefing_facts, morning_message
from core.api_log import trigger
from core.claude_agent import FALLBACK_NOTE, configured as claude_configured
from core.chat import AGENT_DISPLAY_NAMES, ALWAYS_CLAUDE_NODES, CLAUDE_AGENT_NODES, SYNC_WINDOW_DAYS, ask_supervisor, new_turn_id, run_sync, turn_proposal
from core.history import MAX_HISTORY_MESSAGES
from core.schedule import build as build_schedule, markdown as schedule_markdown
from core.telegram_format import md_to_telegram_html, split_message
from core.db import load_env
from core import availability, chat_log, feedback, gear, outbox, resting_hr, strava, today as today_plan, workouts
from core.overview import clear_cache
from core.readiness import freeze_morning, log_midday, night_data
from core.next_session import (
    ProposalError, apply_proposal, discard_proposal, latest_decision, refresh as refresh_next_session,
    replan as replan_next_session, session_line, why_line,
)
from core.strava_notes import build_note, find_noteable, load_activity, publish_note, require_write_scope, strava_url
from logging_config import setup_logging

logger = logging.getLogger("AI_COACH_V1.telegram")

# Per-chat conversation history lives in context.chat_data and is pickled to
# disk, so a bot restart doesn't wipe the thread mid-conversation.
STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
PERSISTENCE_PATH = os.path.join(STATE_DIR, "telegram_bot.pickle")

# After this long without a message, the next one starts a fresh conversation -
# a question this evening shouldn't be interpreted against this morning's thread.
CONVERSATION_IDLE_SECONDS = 3 * 60 * 60

# Set in main() from TELEGRAM_ALLOWED_USER_IDS. Not kept in bot_data: PicklePersistence replaces
# bot_data with its saved copy on startup, which silently dropped it and refused every button press.
ALLOWED_IDS: set[int] = set()

# Scheduled messages (times are local to the athlete, not the UTC server).
LOCAL_TZ = ZoneInfo("Europe/Bratislava")
DEFAULT_BRIEFING_TIME = "07:00"
BRIEFING_SYNC_DAYS = 3
# The morning (core/today.py): from BRIEFING_TIME the check-in, then ONE decision once last night's
# data (core/readiness.night_data: sleep + HRV) is in and the check-in answered, or at
# BRIEFING_CUTOFF anyway (08:00 since 2026-12-02, the athlete's choice; .env BRIEFING_CUTOFF).
DEFAULT_BRIEFING_CUTOFF = "08:00"
BRIEFING_CUTOFF = dtime(8, 0)       # set from .env in main()
BRIEFING_RETRY_MINUTES = 15
MIDDAY_LOG_TIME = dtime(13, 0)
WEEKLY_REVIEW_TIME = dtime(19, 0)   # Sundays (core/weekly_review.py)

# Every command, once: /help and the Telegram "/" menu are both built from this list.
# (group, command, usage after the command, menu text, help text)
COMMANDS = [
    ("📅 Plan and training", "week", "", "The next 7 days of training",
     "the next 7 days with targets and daily carbs; re-plans itself after every sync"),
    ("📅 Plan and training", "workout", "[YYYY-MM-DD]", "Today's workouts - push to Intervals.icu",
     "the day's workouts as structured steps; Push puts one on your Intervals.icu calendar (on to Garmin/Zwift)"),
    ("📅 Plan and training", "briefing", "", "Today's briefing now",
     "today's briefing now (it also arrives every morning)"),
    ("📅 Plan and training", "gear", "[chain|tyres bike [YYYY-MM-DD]]", "Shoes, chains, tyres - km from Strava",
     "running shoes, chain and tyres per bike, from the gear on your Strava activities; buttons record a change (or /gear chain addict 2026-10-01)"),
    ("📅 Plan and training", "gym", "squat 80x5x3, rdl 60x8x3", "Log lifts: squat 80x5x3, rdl 60x8x3",
     "log the main lifts (kg x reps x sets, bw = bodyweight); the plan progresses the weights from them"),
    ("📈 Progress and goals", "progress", "", "Am I getting faster? Markers, verdict, goals, levels",
     "am I getting faster? Markers per 4 weeks, the verdict, your goals, the level of each session type"),
    ("📈 Progress and goals", "weekly", "", "Weekly review: how the week went, changes to approve",
     "the weekly review now (it also arrives every Sunday evening): last week, and up to 3 changes to the plan, each with Apply / Discard"),
    ("📈 Progress and goals", "review", "", "Quarterly review: what worked, load you absorb",
     "the quarterly review: what the coach changed and what followed, the load you absorb"),
    ("🤖 Ask the coach", "twin", "<scenario>", "Ask the Athlete Twin a what-if directly",
     "a what-if straight to the Athlete Twin (projections, climb times, tapers)"),
    ("🤖 Ask the coach", "kom", "<question> | start | pause | stop", "KOM agent: ask, or start/pause/stop it",
     "a question straight to the KOM agent: your KOMs, gained/lost, gap to the KOM on a segment, targets "
     "(always Claude; questions mentioning KOM or segment go there anyway). /kom start runs the whole agent "
     "(sync, alerts, answers), /kom pause keeps it syncing and answering but sends no alerts, /kom stop turns "
     "it off; /kom alone shows which"),
    ("🤖 Ask the coach", "claude", "", "Answer with Claude (default)", "answer with Claude (the default)"),
    ("🤖 Ask the coach", "gemini", "", "Answer with Gemini (can save changes)",
     "answer with Gemini instead (/claude switches back)"),
    ("🤖 Ask the coach", "local", "", "Toggle Local only (home GPU)",
     "toggle Local only: answer with the local model on the home GPU"),
    ("🤖 Ask the coach", "reset", "", "Start a fresh conversation", "start a fresh conversation"),
    ("🔄 Data", "sync", "", "Pull latest activities + wellness",
     "pull the latest activities and wellness from Intervals.icu"),
    ("🔄 Data", "strava", "[YYYY-MM-DD] [context]", "(Re)write the coach note on a Strava activity",
     "(re)write the coach note on a Strava activity (the latest by default), previewed before posting"),
    ("ℹ️ Help", "help", "", "All commands", "this list"),
]


def help_text() -> str:
    lines, group = ["**All commands**"], None
    for g, cmd, usage, _, text in COMMANDS:
        if g != group:
            lines.append(f"\n**{g}**")
            group = g
        lines.append(f"/{cmd}" + (f" `{usage}`" if usage else "") + f" - {text}")
    lines += [
        "\n**Without a command**",
        "Just ask anything about your training - it goes to the right specialist. "
        f"I remember the last {MAX_HISTORY_MESSAGES // 2} exchanges; the thread resets after "
        f"{CONVERSATION_IDLE_SECONDS // 3600}h of silence.",
        "Can't train? \"sick for 3 days\", \"away until Sunday\", \"only 40 min today\", "
        "\"long ride Thursday instead of Tuesday\" - the plan works around those dates.",
        "To change your next session, agree it with the coach and say \"update my plan\" "
        "(nothing changes until you tap Apply).",
    ]
    return "\n".join(lines)


async def send_markdown_to(bot, chat_id: int, text: str):
    """Sends Markdown as Telegram HTML (split to fit), falling back to plain text if rejected.
    Works without an incoming update, so scheduled jobs use it too. Returns the sent messages."""
    sent = []
    for chunk in split_message(text):
        try:
            sent.append(await bot.send_message(chat_id, md_to_telegram_html(chunk), parse_mode=ParseMode.HTML,
                                               disable_web_page_preview=True))
        except BadRequest as e:
            logger.warning(f"Telegram rejected HTML formatting ({e}); resending as plain text.")
            sent.append(await bot.send_message(chat_id, chunk, disable_web_page_preview=True))
    return sent


async def send_markdown(update: Update, text: str):
    await send_markdown_to(update.get_bot(), update.effective_chat.id, text)


async def keep_typing(bot, chat_id: int, stop: asyncio.Event):
    """Telegram's typing indicator expires after ~5s, so refresh it until the reply is ready."""
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception as e:
            logger.debug(f"send_action failed: {e}")
        try:
            await asyncio.wait_for(stop.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


# --- Every message sent is recorded (core/outbox.py), so the coach knows what the athlete answers ---

# "chat" while answering in the dialog (those answers are in the history already); otherwise "bot".
OUTBOX_SOURCE: ContextVar[str] = ContextVar("outbox_source", default="bot")


class RecordingBot(ExtBot):
    """The bot, recording each message it sends or edits - whichever of the many send paths
    (jobs, buttons, replies) it comes from. Telegram returns the text as the athlete sees it."""

    def _record(self, msg):
        if isinstance(msg, Message):
            outbox.record(msg.chat_id, msg.message_id, msg.text or msg.caption, OUTBOX_SOURCE.get())
        return msg

    async def send_message(self, *args, **kwargs):
        return self._record(await super().send_message(*args, **kwargs))

    async def edit_message_text(self, *args, **kwargs):
        return self._record(await super().edit_message_text(*args, **kwargs))


def reply_target(message) -> dict | None:
    """The message the athlete replied to with Telegram's Reply: {message_id, text, from_bot}."""
    r = getattr(message, "reply_to_message", None)
    text = r and (r.text or r.caption)
    if not text:
        return None
    quote = getattr(message, "quote", None)
    return {"message_id": r.message_id, "text": text, "from_bot": bool(r.from_user and r.from_user.is_bot),
            "quote": quote and quote.text}


# --- Conversation history ---

def get_history(chat_data: dict) -> list[dict]:
    """Returns this chat's recent turns, starting fresh if the thread has gone idle."""
    if time.time() - chat_data.get("last_activity", 0) > CONVERSATION_IDLE_SECONDS:
        chat_data["history"] = []
    return chat_data.setdefault("history", [])


def remember_turn(chat_data: dict, question: str, agent: str, reply: str):
    history = chat_data.setdefault("history", [])
    history.append({"role": "user", "content": question})
    history.append({"role": "assistant", "content": reply, "agent": agent})
    del history[:-MAX_HISTORY_MESSAGES]
    chat_data["last_activity"] = time.time()


# --- Handlers ---

async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.chat_data["history"] = []
    await update.effective_message.reply_text("🧹 Conversation cleared - starting fresh.")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_markdown_to(context.bot, update.effective_chat.id, help_text())


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info("Sync triggered from Telegram.")
    await update.effective_message.reply_text(f"Syncing the last {SYNC_WINDOW_DAYS} days from Intervals.icu...")
    stop = asyncio.Event()
    typing = asyncio.create_task(keep_typing(context.bot, update.effective_chat.id, stop))
    try:
        summary = await run_sync(SYNC_WINDOW_DAYS)
        logger.info(f"Sync complete: {summary}")
        await update.effective_message.reply_text(f"✅ {summary}")
    except Exception as e:
        logger.error(f"Sync from Telegram failed: {e}", exc_info=True)
        await update.effective_message.reply_text(f"❌ Sync failed: {e}")
    finally:
        stop.set()
        await typing


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, forced_agent: str | None = None):
    """Runs one question through the graph (optionally pinned to one agent) and replies."""
    stop = asyncio.Event()
    typing = asyncio.create_task(keep_typing(context.bot, update.effective_chat.id, stop))
    source = OUTBOX_SOURCE.set(outbox.CHAT)
    try:
        history = get_history(context.chat_data)
        local_only = bool(context.chat_data.get("local_only"))
        use_claude = chat_uses_claude(context.chat_data) and not local_only and claude_configured()
        turn_id = new_turn_id()
        # What the athlete may be answering: the message they replied to, and the notifications of
        # the last hours (core/outbox.py) - not only the dialog.
        target = reply_target(update.effective_message)
        notices = await asyncio.to_thread(outbox.context, update.effective_chat.id, target)
        with trigger("chat"):
            agent, reply = await ask_supervisor(text, history, agent=forced_agent, local_only=local_only,
                                                turn_id=turn_id, use_claude=use_claude, notices=notices,
                                                reply_to=target and target["text"])
        logger.info(f"Agent '{agent}' replied ({len(reply)} chars, {len(history)} prior messages"
                    + (", replying to a message" if target else "")
                    + (f", {len(notices)} chars of notifications" if notices else "") + "); sending to Telegram.")
        mode = (" · claude" if agent in ALWAYS_CLAUDE_NODES
                else " · local" if local_only else "" if not use_claude or agent not in CLAUDE_AGENT_NODES
                else " · gemini (fallback)" if reply.startswith(FALLBACK_NOTE) else " · claude")
        if reply:
            asked = (f"(replying to: \"{target['text'][:200]}\")\n{text}" if target else text)
            remember_turn(context.chat_data, asked, agent, reply)
            await asyncio.to_thread(chat_log.record, "telegram", asked, reply, agent,
                                    mode.strip(" ·") or "gemini")
        header = f"*→ {AGENT_DISPLAY_NAMES.get(agent, agent)}*{mode}\n\n"
        await send_markdown(update, header + (reply or "(The agent returned an empty reply.)"))
        proposal = await asyncio.to_thread(turn_proposal, turn_id)
        if proposal:
            await update.effective_message.reply_text(proposal_text(proposal), reply_markup=proposal_buttons(proposal["id"]))
    except Exception as e:
        logger.error("Error handling Telegram message", exc_info=True)
        await update.effective_message.reply_text(f"❌ An error occurred: {e}")
    finally:
        OUTBOX_SOURCE.reset(source)
        stop.set()
        await typing


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text
    logger.info(f"Received Telegram message: {text!r}")
    await answer(update, context, text)


async def cmd_twin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = " ".join(context.args).strip()
    if not text:
        await update.effective_message.reply_text(
            "Usage: /twin <scenario>\n\nExamples:\n"
            "/twin where will my CTL be after 6 weeks at 450 TSS/week?\n"
            "/twin how long would Alpe d'Huez take me at 90% FTP, and 2 kg lighter?\n"
            "/twin simulate a 10-day taper before a race on the 25th"
        )
        return
    logger.info(f"Received Telegram /twin request: {text!r}")
    await answer(update, context, text, forced_agent="athlete_twin")


KOM_BUTTONS = {"start": "▶️ Start", "pause": "⏸ Pause (no alerts)", "stop": "⏹ Stop"}


def _kom_switch_markup(now: str) -> InlineKeyboardMarkup:
    """The two modes it isn't in."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"komsw:{m}")
                                  for m, label in KOM_BUTTONS.items() if m != now]])


KOM_SWITCHED = {
    "start": ("▶️ KOM agent ON. It syncs now and every 3 h, sends KOM gained/lost and weather-window alerts, "
              "and answers segment questions.\n/kom pause silences the alerts, /kom stop turns it off."),
    "pause": ("⏸ KOM agent PAUSED: it keeps syncing and answers segment questions, but sends no alerts. KOMs gained "
              "or lost meanwhile come in one message after /kom start; weather windows found meanwhile are dropped.\n"
              "/kom start for alerts again, /kom stop to turn it off."),
    "stop": ("⏹ KOM agent STOPPED: no sync, no alerts, no segment answers - also after a restart.\n"
             "/kom start starts it again (/kom pause: running, without alerts)."),
}


async def _kom_switch(mode: str) -> str:
    """Sets the mode (core/kom_switch.py; a root path unit starts or stops the KOM units)."""
    from core import kom_switch
    mode = kom_switch.ALIASES.get(mode, mode)
    await asyncio.to_thread(kom_switch.set_mode, mode)
    if not await asyncio.to_thread(kom_switch.wait_for, mode != "stop"):
        return "⚠️ The switch is set, but the KOM agent didn't follow within 20 s.\n" + await asyncio.to_thread(kom_switch.status_text)
    return KOM_SWITCHED[mode]


KOM_WORDS = ("start", "pause", "stop", "on", "off", "resume")


async def cmd_kom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from core import kom_switch
    text = " ".join(context.args).strip()
    if text.lower() in KOM_WORDS:
        logger.info(f"KOM agent: {text.lower()} from Telegram")
        await update.effective_message.reply_text(await _kom_switch(text.lower()))
        return
    if not text or text.lower() == "status":
        now = await asyncio.to_thread(kom_switch.current)
        await update.effective_message.reply_text(
            await asyncio.to_thread(kom_switch.status_text) + "\n\nAsk: /kom <question>\nExamples:\n"
            "/kom how many KOMs do I have?\n"
            "/kom how far am I from the KOM on Húšť?\n"
            "/kom which KOMs are within 10% of my best?",
            reply_markup=_kom_switch_markup(now))
        return
    logger.info(f"Received Telegram /kom request: {text!r}")
    await answer(update, context, text, forced_agent="kom")


async def cmd_local(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/local toggles Local only for this chat; /local on|off sets it. Persisted with chat_data."""
    arg = (context.args[0].lower() if context.args else "")
    current = bool(context.chat_data.get("local_only"))
    context.chat_data["local_only"] = {"on": True, "off": False}.get(arg, not current)
    if context.chat_data["local_only"]:
        await update.effective_message.reply_text(
            "🖥 Local only is ON - every answer comes from the local model on your GPU (free, a bit less thorough). "
            "Send /local again to switch back.")
    else:
        cloud = "Claude" if chat_uses_claude(context.chat_data) else "Gemini"
        await update.effective_message.reply_text(f"☁️ Local only is OFF - Coach, Twin, Racing and History use {cloud} again.")


def chat_uses_claude(chat_data) -> bool:
    """Claude is the default cloud model; /gemini (or /claude off) switches this chat to Gemini."""
    return chat_data.get("use_claude", True)


async def set_cloud_model(update: Update, context: ContextTypes.DEFAULT_TYPE, use_claude: bool):
    context.chat_data["use_claude"] = use_claude
    context.chat_data["local_only"] = False
    if use_claude:
        await update.effective_message.reply_text(
            "🟠 Claude is answering - Coach, Twin, Racing and History use Claude on your subscription (Gemini steps in "
            "if it fails).")
    else:
        await update.effective_message.reply_text(
            "☁️ Gemini is answering - Coach, Twin, Racing and History use Gemini. Send /claude to switch back.")


async def cmd_claude(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/claude switches this chat to Claude (the default); /claude off|on sets it. Persisted with chat_data."""
    arg = (context.args[0].lower() if context.args else "")
    await set_cloud_model(update, context, arg != "off")


async def cmd_gemini(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gemini switches this chat to Gemini."""
    await set_cloud_model(update, context, False)


# --- Next-session changes agreed in chat: the coach proposes, the athlete applies ---

def proposal_text(p: dict) -> str:
    return (f"📝 Change your next session to:\n{p['session']}" + (f"\nWhy: {p['why']}" if p.get("why") else "")
            + "\n\nApply updates the dashboard, morning briefing and Strava notes.")


def proposal_buttons(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Apply", callback_data=f"nextsession:apply:{pid}"),
        InlineKeyboardButton("✖ Discard", callback_data=f"nextsession:discard:{pid}"),
    ]])


async def button_allowed(update: Update) -> bool:
    """Button presses bypass the message filters, so each button handler checks the user itself."""
    if update.effective_user.id in ALLOWED_IDS:
        return True
    logger.warning(f"Ignored a button press from user {update.effective_user.id} (not allowed).")
    await update.callback_query.answer("Not allowed.")
    return False


async def on_next_session_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, action, pid = query.data.split(":", 2)
    try:
        if action == "apply":
            await asyncio.to_thread(apply_proposal, int(pid))
            note = "✅ Applied - this is now your next session everywhere."
        else:
            await asyncio.to_thread(discard_proposal, int(pid))
            note = "✖ Discarded - your next session is unchanged."
    except ProposalError as e:
        note = f"⚠️ Not changed: {e}"
    except Exception as e:
        logger.error("Next-session proposal button failed", exc_info=True)
        note = f"❌ Failed: {e}"
    logger.info(f"Next-session proposal #{pid} {action} from Telegram: {note}")
    await query.answer()
    await query.edit_message_text(query.message.text + "\n\n" + note)


# --- Strava coach notes: /strava with preview + buttons ---

def strava_buttons(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Post", callback_data=f"strava:post:{key}"),
        InlineKeyboardButton("🔄 Rewrite", callback_data=f"strava:redo:{key}"),
        InlineKeyboardButton("✖ Cancel", callback_data=f"strava:cancel:{key}"),
    ]])


def strava_preview_text(a: dict, note: str) -> str:
    when = a["start_time"].astimezone(LOCAL_TZ)
    return f"Strava note preview for {a['type']} \"{a['name']}\" ({when:%a %d %b}):\n\n{note}"


async def cmd_strava(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/strava [YYYY-MM-DD] [extra context] - previews a (re)written coach note for a Strava activity."""
    args = list(context.args)
    on_day = None
    if args:
        try:
            on_day = date.fromisoformat(args[0])
            args = args[1:]
        except ValueError:
            pass
    notes = " ".join(args).strip() or None

    a = await asyncio.to_thread(find_noteable, on_day)
    if not a:
        await update.effective_message.reply_text(
            f"No activity found{f' on {on_day}' if on_day else ''}. Usage: /strava [YYYY-MM-DD] [extra context]")
        return

    stop = asyncio.Event()
    typing = asyncio.create_task(keep_typing(context.bot, update.effective_chat.id, stop))
    try:
        note = await asyncio.to_thread(build_note, a, notes)
    except Exception as e:
        logger.error("Building Strava note failed", exc_info=True)
        await update.effective_message.reply_text(f"❌ Couldn't build the note: {e}")
        return
    finally:
        stop.set()
        await typing
    key = secrets.token_hex(4)
    # notes=None means "keep the context given last time" (build_note fell back to it).
    context.chat_data.setdefault("strava_previews", {})[key] = {
        "external_id": a["external_id"], "note": note, "notes": notes if notes is not None else a.get("strava_note_context"),
    }
    await update.effective_message.reply_text(strava_preview_text(a, note), reply_markup=strava_buttons(key),
                                              disable_web_page_preview=True)


async def on_strava_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, action, key = query.data.split(":", 2)
    preview = context.chat_data.get("strava_previews", {}).get(key)
    if not preview:
        await query.answer("This preview has expired - send /strava again.")
        await query.edit_message_reply_markup(None)
        return

    if action == "cancel":
        context.chat_data["strava_previews"].pop(key, None)
        await query.answer("Cancelled.")
        await query.edit_message_text(query.message.text + "\n\n✖ Cancelled - nothing posted.")
        return

    a = await asyncio.to_thread(load_activity, preview["external_id"])
    if action == "redo":
        await query.answer("Rewriting...")
        note = await asyncio.to_thread(build_note, a, preview["notes"] or "")
        preview["note"] = note
        await query.edit_message_text(strava_preview_text(a, note), reply_markup=strava_buttons(key),
                                      disable_web_page_preview=True)
        return

    await query.answer("Posting to Strava...")
    try:
        require_write_scope()
        token = await asyncio.to_thread(strava.access_token)
        strava_id = await asyncio.to_thread(publish_note, a, preview["note"], token, preview["notes"] or "")
    except Exception as e:
        logger.error("Posting Strava note failed", exc_info=True)
        await query.edit_message_text(query.message.text + f"\n\n❌ Posting failed: {e}")
        return
    context.chat_data["strava_previews"].pop(key, None)
    logger.info(f"Strava note posted for {preview['external_id']} from Telegram.")
    await query.edit_message_text(query.message.text + f"\n\n✅ Posted to Strava: {strava_url(strava_id)}",
                                  disable_web_page_preview=True)


# --- The morning: check-in first, then ONE decision and ONE message (core/today.py) ---
# (Activities are synced every 30 min by the host cron hitting /sync-data.)
# From BRIEFING_TIME the bot syncs every BRIEFING_RETRY_MINUTES. The check-in goes out as soon as
# last night's data is in (the athlete is up and the watch synced) or CHECKIN_MINUTES before the
# cutoff at the latest - then with a "sync your watch" line if the night is still missing. The
# day is decided when the night is in AND the check-in is answered, or at BRIEFING_CUTOFF with
# whatever is there. Then one message: the facts, today's workouts with Push buttons and the
# coach's why. Afterwards the plan changes only on a real event (core/today.check: worse
# readiness, today's availability): the message is edited in place and one short line says what
# changed. Nothing is sent when nothing changed.

CHECKIN_MINUTES = 30
TODAY_CHECK_MINUTES = 10
MORNING_LOCK = asyncio.Lock()   # the job and a check-in answer must not both send the message


def today_buttons(day: dict) -> InlineKeyboardMarkup | None:
    """Push / Skip / Update per workout of the day, under the morning message."""
    rows = []
    for w in day.get("workouts", []):
        if w.get("done"):
            continue
        cb = lambda action, w=w: f"tp:{action}:{day['date']}:{w['kind']}"
        short = w["title"]
        if not w.get("in_plan", True):
            if w["status"] == "pushed":
                rows.append([InlineKeyboardButton(f"🗑 Remove {short}", callback_data=cb("remove"))])
        elif w["status"] == "queued":
            rows.append([InlineKeyboardButton(f"✖ Cancel {short}", callback_data=cb("skip"))])
        elif w["status"] == "pushed":
            if w.get("changed"):
                rows.append([InlineKeyboardButton(f"⬆️ Update {short}", callback_data=cb("push"))])
        else:
            row = [InlineKeyboardButton(f"⬆️ Push {short}", callback_data=cb("push"))]
            if w["status"] != "skipped":
                row.append(InlineKeyboardButton("✖ Skip", callback_data=cb("skip")))
            rows.append(row)
    return InlineKeyboardMarkup(rows) if rows else None


async def _render_today(chat_data: dict) -> tuple[str, InlineKeyboardMarkup | None, dict | None]:
    """(markdown, buttons, locked plan) of the morning message as it stands now. The facts are the
    morning's (kept from when it was sent); the sessions are today's locked plan."""
    today = _local_today()
    kept = chat_data.get("today_facts") or {}
    facts = kept.get("facts") if kept.get("date") == today.isoformat() else None
    if not facts:
        with trigger("briefing"):
            facts = await asyncio.to_thread(build_briefing_facts)
        chat_data["today_facts"] = {"date": today.isoformat(), "facts": facts}
    plan = await asyncio.to_thread(today_plan.load)
    day = await asyncio.to_thread(workouts.for_day, today)
    markup = today_buttons(day)
    if plan and plan.get("proposal"):   # amber on a locked day: the athlete decides (core/today.py)
        ask = [InlineKeyboardButton("✂️ Shorten it", callback_data=f"ta:yes:{plan['date']}"),
               InlineKeyboardButton("✋ Keep as planned", callback_data=f"ta:no:{plan['date']}")]
        markup = InlineKeyboardMarkup([ask] + (list(markup.inline_keyboard) if markup else []))
    return morning_message(facts, plan, day), markup, plan


async def _send_or_edit(bot, chat_id: int, text: str, markup, message_id: int | None = None):
    """Sends (or edits) one HTML message, plain text if Telegram rejects the formatting."""
    for html_first in (True, False):
        body = md_to_telegram_html(text) if html_first else text
        mode = ParseMode.HTML if html_first else None
        try:
            if message_id:
                return await bot.edit_message_text(body, chat_id=chat_id, message_id=message_id, parse_mode=mode,
                                                   reply_markup=markup, disable_web_page_preview=True)
            return await bot.send_message(chat_id, body, parse_mode=mode, reply_markup=markup,
                                          disable_web_page_preview=True)
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return None
            if not html_first:
                raise
            logger.warning(f"Telegram rejected HTML formatting ({e}); trying plain text.")


async def deliver_briefing(bot, chat_id: int, chat_data: dict, synced: bool = False, force: bool = False):
    """The morning message. force=True (the scheduled check, or the check-in finishing) fixes the
    morning verdict and locks today's plan even if last night's data isn't complete; a manual
    /briefing only does once the data is in - before that it is a preview."""
    stop = asyncio.Event()
    typing = asyncio.create_task(keep_typing(bot, chat_id, stop))
    try:
        async with MORNING_LOCK:
            if force and (p := await asyncio.to_thread(today_plan.load)) and p.get("message"):
                return   # already sent today
            if not synced:
                try:
                    await run_sync(BRIEFING_SYNC_DAYS)  # last night's HRV + yesterday's sessions
                except Exception as e:
                    logger.warning(f"Pre-briefing sync failed, using stored data: {e}")
            clear_cache()
            morning = None
            try:   # the morning verdict holds for the day (core/readiness.py)
                morning = await asyncio.to_thread(freeze_morning, None, force)
            except Exception:
                logger.error("Storing the morning readiness failed", exc_info=True)
            if morning:
                await asyncio.to_thread(today_plan.decide, None, morning)
                try:   # the next session's why, for today's sessions
                    await asyncio.to_thread(refresh_next_session, True)
                except Exception:
                    logger.error("Morning next-session refresh failed", exc_info=True)
                try:   # queued / changed workouts go to Intervals.icu now, after the morning check
                    await asyncio.to_thread(workouts.morning_sync, _local_today())
                except Exception:
                    logger.error("Morning workout sync failed", exc_info=True)
            chat_data.pop("today_facts", None)       # fresh facts for a new message
            text, markup, plan = await _render_today(chat_data)
            msg = await _send_or_edit(bot, chat_id, text, markup)
            if plan and msg:
                await asyncio.to_thread(today_plan.set_message, chat_id, msg.message_id, plan["version"])
                if plan.get("proposal"):
                    await asyncio.to_thread(today_plan.mark_proposal_sent)
        logger.info(f"Briefing sent to {chat_id}" + (f" (today's plan v{plan['version']})." if plan else " (preview)."))
        if not await asyncio.to_thread(feedback.checkin_asked, _local_today()):
            await send_checkin(bot, chat_id)
    except Exception as e:
        logger.error("Briefing failed", exc_info=True)
        await bot.send_message(chat_id, f"❌ Morning briefing failed: {e}")
    finally:
        stop.set()
        await typing


async def sync_today_message(bot, chat_data: dict) -> bool:
    """When today's plan changed since its message was sent: edit the message in place and say
    in one line what changed. Returns True if it did."""
    plan = await asyncio.to_thread(today_plan.message_behind)
    if not plan:
        return False
    m = plan["message"]
    text, markup, plan = await _render_today(chat_data)
    try:
        await _send_or_edit(bot, m["chat_id"], text, markup, m["message_id"])
        message_id = m["message_id"]
    except BadRequest as e:     # too old to edit, deleted...: send it again
        logger.warning(f"Editing the morning message failed ({e}); sending it again.")
        message_id = (await _send_or_edit(bot, m["chat_id"], text, markup)).message_id
    await asyncio.to_thread(today_plan.set_message, m["chat_id"], message_id, plan["version"])
    last = plan["history"][-1]
    removed = await asyncio.to_thread(workouts.remove_dropped, _local_today())   # a dropped session leaves the watch too
    day = await asyncio.to_thread(workouts.for_day, _local_today())
    now = ", ".join(f"{w['name'].replace(' (AI coach)', '')}"
                    + (f" {w['moving_time_sec'] // 60} min" if w.get("moving_time_sec") else "")
                    for w in day["workouts"] if w.get("in_plan", True) and not w.get("done")) or "rest"
    changed = [w for w in day["workouts"] if w.get("changed")]
    await bot.send_message(
        m["chat_id"], f"🔄 Today's plan changed - {last['reason']}.\nNow: {now}."
        + "".join(f"\n{line}" for line in removed)
        + ("\nTap Update on the morning message to send it to your watch." if changed else "")
        + "\n(The morning message is updated.)", reply_to_message_id=message_id)
    logger.info(f"Today's plan message updated to v{plan['version']}.")
    return True


async def send_proposal(bot, chat_data: dict) -> bool:
    """An amber proposal made after the morning message went out: the message is redrawn with
    Shorten / Keep, and one short line points to it. Returns True if it did."""
    plan = await asyncio.to_thread(today_plan.proposal_unsent)
    if not plan or not plan.get("message"):
        return False   # before the morning message: that message carries it
    m = plan["message"]
    text, markup, _ = await _render_today(chat_data)
    try:
        await _send_or_edit(bot, m["chat_id"], text, markup, m["message_id"])
    except BadRequest as e:
        logger.warning(f"Redrawing the morning message for the proposal failed: {e}")
    p = plan["proposal"]
    await bot.send_message(m["chat_id"], f"🟠 Readiness is amber now ({p['verdict']}).\nShorten today's session, "
                           "or keep it as planned? (buttons on the morning message)", reply_to_message_id=m["message_id"])
    await asyncio.to_thread(today_plan.mark_proposal_sent)
    return True


async def on_kom_switch_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await button_allowed(update):
        return
    mode = query.data.split(":", 1)[1]
    await query.answer({"start": "Starting...", "pause": "Pausing...", "stop": "Stopping..."}.get(mode, "Switching..."))
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except BadRequest:
        pass
    logger.info(f"KOM agent: {mode} from a Telegram button")
    await context.bot.send_message(query.message.chat_id, await _kom_switch(mode))


async def job_duplicates(context: ContextTypes.DEFAULT_TYPE):
    """A session recorded twice (core/indoor.py): asked once, in the daytime - delete the copy on
    Intervals.icu, or keep both."""
    from core import indoor
    from core.notify import quiet
    if quiet():
        return
    try:
        for e in await asyncio.to_thread(indoor.unsent):
            markup = InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 Delete the copy in Intervals.icu", callback_data=f"dup:delete:{e['drop']}")],
                [InlineKeyboardButton("↩️ Keep both (not a duplicate)", callback_data=f"dup:keep:{e['drop']}")]])
            await context.bot.send_message(context.job.chat_id, indoor.message(e), reply_markup=markup)
            await asyncio.to_thread(indoor.mark_sent, e["drop"])
    except Exception:
        logger.error("Sending duplicate recordings failed", exc_info=True)


async def on_duplicate_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from core import indoor
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, action, drop = query.data.split(":", 2)
    await query.answer("Working..." if action == "delete" else "Kept both.")
    try:
        text = await asyncio.to_thread(indoor.resolve, int(drop), action)
    except Exception as e:
        logger.error("Duplicate button failed", exc_info=True)
        text = f"❌ Failed: {e}"
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except BadRequest:
        pass
    await context.bot.send_message(query.message.chat_id, text)


async def job_flush_held(context: ContextTypes.DEFAULT_TYPE):
    """Notifications held overnight (core/notify.py quiet hours) go out once the night is over."""
    try:
        from core.notify import flush_held
        n = await asyncio.to_thread(flush_held)
        if n:
            logger.info(f"Sent {n} notification(s) held overnight.")
    except Exception:
        logger.error("Sending the held notifications failed", exc_info=True)


async def job_today_check(context: ContextTypes.DEFAULT_TYPE):
    """Every TODAY_CHECK_MINUTES: today's locked plan against what may change it (core/today.check -
    the app also runs it after every sync), and the morning message brought up to date."""
    try:
        await asyncio.to_thread(today_plan.check)
        await sync_today_message(context.bot, context.chat_data)
        await send_proposal(context.bot, context.chat_data)
    except Exception:
        logger.error("Checking today's plan failed", exc_info=True)


async def on_amber_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shorten / Keep for an amber proposal (core/today.resolve_proposal). Shorten sends the shorter
    workout to Intervals.icu at once (same event) - the athlete just approved it."""
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, answer, day = query.data.split(":", 2)
    if day != _local_today().isoformat():
        await query.answer("That was another day's question.")
        return
    accept = answer == "yes"
    await query.answer("Shortening..." if accept else "Kept as planned.")
    note = None
    try:
        change = await asyncio.to_thread(today_plan.resolve_proposal, accept)
        if change:
            sent = await asyncio.to_thread(workouts.send_changed, _local_today())
            note = "✂️ Shortened." + ("\n" + "\n".join(sent) if sent else "")
    except Exception as e:
        logger.error("Amber answer failed", exc_info=True)
        note = f"❌ Failed: {e}"
    logger.info(f"Amber proposal for {day}: {'shorten' if accept else 'keep'}.")
    text, markup, plan = await _render_today(context.chat_data)
    try:
        await _send_or_edit(context.bot, query.message.chat_id, text, markup, query.message.message_id)
        if plan:
            await asyncio.to_thread(today_plan.set_message, query.message.chat_id, query.message.message_id,
                                    plan["version"])
    except BadRequest as e:
        logger.warning(f"Redrawing the morning message failed: {e}")
    if note:
        await context.bot.send_message(query.message.chat_id, note)


async def job_briefing(context: ContextTypes.DEFAULT_TYPE):
    """From BRIEFING_TIME: sync; send the check-in once the night is in (or CHECKIN_MINUTES before
    the cutoff); decide and send the morning message once the night is in and the check-in is
    answered, or at the cutoff; otherwise check again in BRIEFING_RETRY_MINUTES."""
    chat_id = context.job.chat_id
    if (p := await asyncio.to_thread(today_plan.load)) and p.get("message"):
        return   # already decided and sent today
    try:
        await run_sync(BRIEFING_SYNC_DAYS)
    except Exception as e:
        logger.warning(f"Pre-briefing sync failed, using stored data: {e}")
    try:
        night = await asyncio.to_thread(night_data)
    except Exception:
        logger.error("Checking last night's data failed - deciding now", exc_info=True)
        night = {"ready": True, "missing": []}
    today = _local_today()
    now = datetime.now(LOCAL_TZ)
    checkin_at = (datetime.combine(today, BRIEFING_CUTOFF) - timedelta(minutes=CHECKIN_MINUTES)).time()
    if not await asyncio.to_thread(feedback.checkin_asked, today) and (night["ready"] or now.time() >= checkin_at):
        await send_checkin(context.bot, chat_id, None if night["ready"] else night["missing"])
    checked_in = await asyncio.to_thread(feedback.checkin_complete, today)
    if (night["ready"] and checked_in) or now.time() >= BRIEFING_CUTOFF:
        await deliver_briefing(context.bot, chat_id, context.chat_data, synced=True, force=True)
        return
    waits = ([] if night["ready"] else night["missing"]) + ([] if checked_in else ["your check-in"])
    logger.info(f"Morning waits for: {', '.join(waits)}; next check in {BRIEFING_RETRY_MINUTES} min.")
    context.job_queue.run_once(job_briefing, BRIEFING_RETRY_MINUTES * 60, chat_id=chat_id,
                               name=f"briefing-retry-{chat_id}")


async def job_midday_log(context: ContextTypes.DEFAULT_TYPE):
    """13:00: log morning vs now (core/readiness.py), then - Mondays and Thursdays - set the
    Intervals.icu resting HR to the watch's 7-day median (core/resting_hr.py)."""
    try:
        await asyncio.to_thread(log_midday)
    except Exception:
        logger.error("Midday readiness log failed", exc_info=True)
    try:
        await asyncio.to_thread(resting_hr.maybe_set, _local_today())
    except Exception:
        logger.error("Setting the Intervals.icu resting HR failed", exc_info=True)


# --- Athlete feedback (core/feedback.py): RPE + legs after each session, morning check-in ---
# A few taps each. Answers that change readiness re-plan the next session and say so.

FEEDBACK_EVERY_MINUTES = 10
QUIET_FROM_HOUR, QUIET_UNTIL_HOUR = 22, 7  # local time: no session questions at night


def _local_today() -> date:
    return datetime.now(LOCAL_TZ).date()


def rpe_buttons(eid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(str(n), callback_data=f"fb:rpe:{eid}:{n}") for n in row]
                                 for row in ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10))])


def legs_buttons(eid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"fb:legs:{eid}:{key}")
                                  for key, label in feedback.LEGS.items()]])


def body_buttons(day: str) -> InlineKeyboardMarkup:
    labels = {**feedback.BODY, "tired": "😴 Very tired (rough night)", "off": "🤧 Unwell", "ill": "🤒 Ill"}
    b = lambda k: InlineKeyboardButton(labels[k], callback_data=f"fb:body:{day}:{k}")
    return InlineKeyboardMarkup([[b(k) for k in ("fresh", "normal", "sore", "very_sore")],
                                 [b("tired")], [b("off"), b("ill")]])


def sleep_buttons(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"fb:sleep:{day}:{key}")
                                  for key, label in feedback.SLEEP.items()]])


def stress_buttons(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"fb:stress:{day}:{key}")
                                  for key, label in feedback.STRESS.items()]])


def motivation_buttons(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"fb:mot:{day}:{key}")
                                  for key, label in feedback.MOTIVATION.items()]])


async def send_checkin(bot, chat_id: int, night_missing: list[str] | None = None):
    """The morning check-in - before the day is decided, so the answers shape it. `night_missing`:
    last night's watch data isn't in yet - ask to sync it in the same message."""
    day = _local_today()
    if await asyncio.to_thread(feedback.today_checkin, day):
        return
    await asyncio.to_thread(feedback.mark_checkin_asked, day)
    start = datetime.combine(day - timedelta(days=1), dtime(0), LOCAL_TZ)
    yesterday = await asyncio.to_thread(feedback.checkin_sessions, start, start + timedelta(days=1))
    after = (" after yesterday's " + ", ".join(f"{a['name']} ({a['type']})" for a in yesterday)) if yesterday else ""
    watch = (f"\n\n⌚ Last night isn't in Garmin yet ({', '.join(night_missing)}) - open Garmin Connect so the watch "
             f"syncs. Today's plan comes once it's in, {BRIEFING_CUTOFF:%H:%M} at the latest.") if night_missing else ""
    await bot.send_message(chat_id, f"☀️ Morning check-in - how do you feel this morning{after}?{watch}",
                           reply_markup=body_buttons(day.isoformat()))


async def job_session_feedback(context: ContextTypes.DEFAULT_TYPE):
    hour = datetime.now(LOCAL_TZ).hour
    if hour >= QUIET_FROM_HOUR or hour < QUIET_UNTIL_HOUR:
        return
    for a in await asyncio.to_thread(feedback.sessions_to_ask):
        await asyncio.to_thread(feedback.mark_asked, a["external_id"])
        minutes = round((a["moving_time_sec"] or 0) / 60)
        await context.bot.send_message(
            context.job.chat_id,
            f"🏁 {a['name']} ({a['type']}, {minutes} min)\nHow hard was it? RPE 1 = very easy ... 10 = all out",
            reply_markup=rpe_buttons(a["external_id"]))
        logger.info(f"Asked for feedback on {a['external_id']}.")


async def replan_and_send(bot, chat_id: int, chat_data: dict, reason: str):
    """Your answer changed things: recompute the week, today's plan and the next session. Today's
    morning message is edited if today changed; otherwise one line only if the next session did."""
    before = await asyncio.to_thread(latest_decision)
    await asyncio.to_thread(replan_next_session)
    if await sync_today_message(bot, chat_data):
        return
    d = await asyncio.to_thread(latest_decision)
    if d and (not before or session_line(before["decision"]) != session_line(d["decision"])):
        why = why_line(d["decision"])
        await send_markdown_to(bot, chat_id, f"🔄 {reason} - next session updated:\n**{session_line(d['decision'])}**"
                               + (f"\n_{why}_" if why else ""))


async def after_checkin(bot, chat_id: int, chat_data: dict, ill: bool = False):
    """The check-in is done. Before the decision: decide now if the night is in (or the athlete is
    ill, or it's past the cutoff), else the morning job decides once it is. After it: a late answer
    can only make the day easier - the plan is re-checked and the message edited if it changed."""
    today = _local_today()
    if not (p := await asyncio.to_thread(today_plan.load)) or not p.get("message"):
        night = await asyncio.to_thread(night_data)
        if ill or night["ready"] or datetime.now(LOCAL_TZ).time() >= BRIEFING_CUTOFF:
            await deliver_briefing(bot, chat_id, chat_data, force=True)
        else:
            await bot.send_message(chat_id, "Thanks! Today's plan comes as soon as last night's watch data is in "
                                             f"({BRIEFING_CUTOFF:%H:%M} at the latest).")
        return
    _, amber = await asyncio.to_thread(feedback.signals, today)
    if ill or amber:
        await replan_and_send(bot, chat_id, chat_data, "Taking your check-in into account")


async def on_feedback_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, step, key, value = query.data.split(":", 3)
    chat_id = query.message.chat_id
    await query.answer()
    try:
        if step == "rpe":
            await asyncio.to_thread(feedback.save_session, key, rpe=int(value))
            await query.edit_message_text(f"{query.message.text.splitlines()[0]}\nRPE {value} ✓ - and your legs?",
                                          reply_markup=legs_buttons(key))
        elif step == "legs":
            await asyncio.to_thread(feedback.save_session, key, legs=value)
            await query.edit_message_text(f"{query.message.text.splitlines()[0]}\n"
                                          f"{query.message.text.splitlines()[-1].split(' - ')[0]}, legs "
                                          f"{feedback.LEGS[value].lower()} ✓ Thanks!")
            if re.search(r"\((WeightTraining|Workout),", query.message.text.splitlines()[0]):
                await context.bot.send_message(chat_id, GYM_HINT)
            _, amber = await asyncio.to_thread(feedback.signals)
            if any("last hard session" in r for r in amber):
                await replan_and_send(context.bot, chat_id, context.chat_data,
                                      "That session took more out of you than planned")
        elif step == "body":
            day = date.fromisoformat(key)
            await asyncio.to_thread(feedback.save_checkin, day, body=value)
            if value == "ill":
                await asyncio.to_thread(availability.add, "sick", day, 1, None, "morning check-in")
                await query.edit_message_text(
                    f"🤒 Noted - ill today ({day:%a %d %b}), no training. Get well! If it lasts longer, just tell me "
                    "(e.g. \"sick for 3 days\") and I'll keep the dates; normal training resumes by itself after them.")
                await after_checkin(context.bot, chat_id, context.chat_data, ill=True)
            elif value == "tired":   # a rough night: the sleep answer is given
                await asyncio.to_thread(feedback.save_checkin, day, sleep="poor")
                await query.edit_message_text(f"Body: {feedback.BODY[value].lower()} ✓ - life stress right now "
                                              "(work, family)?", reply_markup=stress_buttons(key))
            else:
                await query.edit_message_text(f"Body: {feedback.BODY[value].lower()} ✓ - how did you sleep?",
                                              reply_markup=sleep_buttons(key))
        elif step == "sleep":
            await asyncio.to_thread(feedback.save_checkin, date.fromisoformat(key), sleep=value)
            await query.edit_message_text(f"{query.message.text.split(' - ')[0]}, sleep: {feedback.SLEEP[value].lower()} ✓"
                                          " - life stress right now (work, family)?", reply_markup=stress_buttons(key))
        elif step == "stress":
            await asyncio.to_thread(feedback.save_checkin, date.fromisoformat(key), stress=value)
            await query.edit_message_text(f"{query.message.text.split(' - ')[0]}, stress: {feedback.STRESS[value].lower()} ✓"
                                          " - and motivation?", reply_markup=motivation_buttons(key))
        elif step == "mot":
            day = date.fromisoformat(key)
            await asyncio.to_thread(feedback.save_checkin, day, motivation=value)
            c = await asyncio.to_thread(feedback.today_checkin, day)
            await query.edit_message_text(
                f"Body: {feedback.BODY.get(c['body'], '?').lower()}, sleep: {feedback.SLEEP.get(c['sleep'], '?').lower()}, "
                f"stress: {feedback.STRESS.get(c['stress'], '?').lower()}, motivation: "
                f"{feedback.MOTIVATION[value].lower()} ✓ Thanks!")
            await after_checkin(context.bot, chat_id, context.chat_data)
    except Exception as e:
        logger.error("Feedback button failed", exc_info=True)
        await context.bot.send_message(chat_id, f"❌ Couldn't save that: {e}")


GYM_HINT = ("🏋️ Log the main lifts so next time's weights progress: /gym squat 80x5x3, rdl 60x8x3, "
            "pull-up bwx8x3  (kg x reps x sets, bw = bodyweight)")


async def cmd_gym(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gym [YYYY-MM-DD] squat 80x5x3, rdl 60x8x3 - logs lifts (core/gym_log.py)."""
    from core import gym_log
    text = update.effective_message.text.partition(" ")[2].strip()
    day = _local_today()
    m = re.match(r"(\d{4}-\d{2}-\d{2})\s+(.*)", text, re.S)
    if m:
        day, text = date.fromisoformat(m.group(1)), m.group(2)
    if not text:
        await update.effective_message.reply_text(GYM_HINT)
        return
    items, bad = gym_log.parse(text)
    if not items:
        await update.effective_message.reply_text("I couldn't read that. " + GYM_HINT)
        return
    try:
        eid = await asyncio.to_thread(gym_log.save, day, items)
    except Exception as e:
        logger.error("Saving gym log failed", exc_info=True)
        await update.effective_message.reply_text(f"❌ Couldn't save: {e}")
        return
    lines = [f"✅ Logged for {day:%a %d %b}" + ("" if eid else " (no gym activity synced for that day yet)") + ":"]
    lines += [f"- {gym_log.fmt(i)}" for i in items]
    if bad:
        lines.append("Skipped (couldn't read): " + "; ".join(bad))
    lines.append("Next time: " + "; ".join(gym_log.next_step(i, None) for i in items)
                 + " - repeat the weight instead if this felt RPE 9-10.")
    await update.effective_message.reply_text("\n".join(lines))


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info("Week ahead requested via /week.")
    try:
        text = await asyncio.to_thread(lambda: schedule_markdown(build_schedule()))
    except Exception as e:
        logger.error("Week-ahead plan failed", exc_info=True)
        text = f"❌ Couldn't build the week ahead: {e}"
    await send_markdown_to(context.bot, update.effective_chat.id, text)


async def deliver_weekly_review(bot, chat_id: int):
    """Writes the weekly review and sends it: the summary, then each proposal with Apply / Discard."""
    from core import weekly_review
    stop = asyncio.Event()
    typing = asyncio.create_task(keep_typing(bot, chat_id, stop))
    try:
        review = await asyncio.to_thread(weekly_review.run)
    except Exception as e:
        logger.error("Weekly review failed", exc_info=True)
        await bot.send_message(chat_id, f"❌ Weekly review failed: {e}")
        return
    finally:
        stop.set()
        await typing
    await send_markdown_to(bot, chat_id, weekly_review.markdown(review))
    for p in review["proposals"]:
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Apply", callback_data=f"wr:apply:{review['date']}:{p['id']}"),
            InlineKeyboardButton("✖ Discard", callback_data=f"wr:discard:{review['date']}:{p['id']}"),
        ]])
        text = weekly_review.proposal_text(p)
        try:
            await bot.send_message(chat_id, md_to_telegram_html(text), parse_mode=ParseMode.HTML, reply_markup=buttons)
        except BadRequest:
            await bot.send_message(chat_id, text, reply_markup=buttons)


def gear_buttons(items: list[dict]) -> InlineKeyboardMarkup | None:
    rows = [[InlineKeyboardButton(f"{gear.PARTS[i['part']]} done - {g['name'][:18]}", callback_data=f"gear:{g['id']}:{i['part']}")
             for i in g["items"] if i["part"] in gear.PARTS] for g in items if g["kind"] == "bike"]
    rows = [r for r in rows if r]
    return InlineKeyboardMarkup(rows) if rows else None


async def cmd_gear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gear: the status; /gear chain|tyres <bike words> [YYYY-MM-DD] [checked]: records a change."""
    args = context.args or []
    chat_id = update.effective_chat.id
    try:
        if args:
            part = {"chain": "chain", "chains": "chain", "tyre": "tyres", "tyres": "tyres", "tire": "tyres",
                    "tires": "tyres"}.get(args[0].lower())
            if not part:
                await context.bot.send_message(chat_id, "Usage: /gear chain|tyres <bike> [YYYY-MM-DD] [checked]")
                return
            day = next((date.fromisoformat(a) for a in args[1:] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)), None)
            note = "checked" if any(a.lower() == "checked" for a in args[1:]) else "replaced"
            words = [a.lower() for a in args[1:] if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a) and a.lower() != "checked"]
            items = await asyncio.to_thread(gear.status)
            bikes = [g for g in items if g["kind"] == "bike" and all(w in g["name"].lower() for w in words)]
            if len(bikes) != 1:
                names = ", ".join(g["name"] for g in items if g["kind"] == "bike")
                await context.bot.send_message(chat_id, f"Which bike? {names}")
                return
            await asyncio.to_thread(gear.record, bikes[0]["id"], part, day, note)
            await context.bot.send_message(chat_id, f"✅ {bikes[0]['name']}: {part} {note} on {(day or date.today()):%d.%m.%Y}.")
        items = await asyncio.to_thread(gear.status)
        await _send_or_edit(context.bot, chat_id, gear.text(items), gear_buttons(items))
    except Exception as e:
        logger.error("Gear status failed", exc_info=True)
        await context.bot.send_message(chat_id, f"❌ Gear status failed: {e}")


async def on_gear_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """🔗 Chain done / 🛞 Tyres done: recorded today (replaced); the message is redrawn."""
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, gid, part = query.data.split(":", 2)
    try:
        await asyncio.to_thread(gear.record, gid, part)
        await query.answer(f"{part.title()} recorded for today.")
        items = await asyncio.to_thread(gear.status)
        await _send_or_edit(context.bot, query.message.chat_id, gear.text(items), gear_buttons(items),
                            query.message.message_id)
    except Exception as e:
        logger.error("Gear button failed", exc_info=True)
        await query.answer(f"Failed: {e}"[:190], show_alert=True)


async def cmd_weekly(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await deliver_weekly_review(context.bot, update.effective_chat.id)


async def job_weekly_review(context: ContextTypes.DEFAULT_TYPE):
    if datetime.now(LOCAL_TZ).weekday() == 6:
        await deliver_weekly_review(context.bot, context.job.chat_id)


async def on_weekly_review_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from core import weekly_review
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, action, review_date, pid = query.data.split(":", 3)
    await query.answer("Applying..." if action == "apply" else "Discarding...")
    try:
        note = await asyncio.to_thread(weekly_review.resolve, review_date, int(pid), action == "apply")
    except Exception as e:
        logger.error("Weekly review button failed", exc_info=True)
        note = f"Failed: {e}"
    logger.info(f"Weekly review {review_date} #{pid} {action}: {note}")
    await query.edit_message_text(query.message.text + "\n\n" + ("✅ " if note.startswith("Applied") else "• ") + note)


async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The quarterly review so far (core/adjustments.py): adjustments and what followed, load absorbed, goals."""
    from core import adjustments
    try:
        reply = await asyncio.to_thread(adjustments.review)
    except Exception as e:
        logger.error("Review failed", exc_info=True)
        reply = f"❌ Couldn't build the review: {e}"
    await send_markdown_to(context.bot, update.effective_chat.id, reply)


async def cmd_progress(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The nightly progress check (core/progress.py) and the current progression levels."""
    from core import progress, progression
    try:
        def text():
            levels = progression.context().get("levels") or {}
            names = {"sweet_spot": "Sweet spot", "threshold": "Threshold", "vo2": "VO2max", "tempo": "Tempo",
                     "run_threshold": "Run threshold", "run_tempo": "Run tempo", "run_hills": "Hills"}
            lines = [f"{names[t]}: level {v['level']}, next {v['next_dose']}" for t, v in levels.items()]
            from core import goals
            g = goals.markdown()
            return (progress.markdown() + (f"\n\n{g}" if g else "")
                    + ("\n\n*Progression levels*\n" + "\n".join(lines) if lines else ""))
        reply = await asyncio.to_thread(text)
    except Exception as e:
        logger.error("Progress report failed", exc_info=True)
        reply = f"❌ Couldn't build the progress report: {e}"
    await send_markdown_to(context.bot, update.effective_chat.id, reply)


# --- Structured workouts (core/workouts.py): built every morning, pushed to Intervals.icu on a tap ---

def workout_buttons(day: str, w: dict) -> InlineKeyboardMarkup | None:
    cb = lambda action: f"wo:{action}:{day}:{w['kind']}"
    if not w.get("in_plan", True):
        return InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Remove from Intervals", callback_data=cb("remove"))]])
    if w["status"] == "queued":
        return InlineKeyboardMarkup([[InlineKeyboardButton("✖ Cancel", callback_data=cb("skip"))]])
    if w["status"] == "pushed":
        row = [InlineKeyboardButton("🗑 Remove", callback_data=cb("remove"))]
        if w.get("changed"):
            row.insert(0, InlineKeyboardButton("⬆️ Update", callback_data=cb("push")))
        return InlineKeyboardMarkup([row])
    row = [InlineKeyboardButton("⬆️ Push to Intervals", callback_data=cb("push"))]
    if w["status"] != "skipped":
        row.append(InlineKeyboardButton("✖ Skip", callback_data=cb("skip")))
    return InlineKeyboardMarkup([row])


async def send_workouts(bot, chat_id: int, on_day: date | None = None, only_open: bool = False):
    """One message per workout of the day, with Push/Skip. only_open (the morning run) leaves out
    workouts already pushed or skipped, unless the plan changed after the push."""
    try:
        day = await asyncio.to_thread(workouts.for_day, on_day)
    except Exception as e:
        logger.error("Building workouts failed", exc_info=True)
        await bot.send_message(chat_id, f"❌ Couldn't build today's workouts: {e}")
        return
    items = [w for w in day["workouts"]
             if not only_open or w["status"] == "draft" or w.get("changed") or not w.get("in_plan", True)]
    if not day["workouts"] and not only_open:
        await bot.send_message(chat_id, f"No training planned for {day['date']} ({day.get('status', 'rest')}).")
    for w in items:
        await bot.send_message(chat_id, workouts.telegram_text(day, w), reply_markup=workout_buttons(day["date"], w))


async def cmd_workout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    on_day = None
    if context.args:
        try:
            on_day = date.fromisoformat(context.args[0])
        except ValueError:
            await update.effective_message.reply_text("Usage: /workout [YYYY-MM-DD]")
            return
    await send_workouts(context.bot, update.effective_chat.id, on_day)


async def on_workout_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, action, day, kind = query.data.split(":", 3)
    await query.answer({"push": "Sending to Intervals.icu (or queued for the morning check)...", "remove": "Removing...", "skip": "Skipped."}.get(action))
    try:
        w = await asyncio.to_thread(workouts.act, day, kind, action)
        d = await asyncio.to_thread(workouts.for_day, date.fromisoformat(day))
        w = next((x for x in d["workouts"] if x["kind"] == kind), w)
        text = workouts.telegram_text(d, w)
        markup = workout_buttons(day, w) if any(x["kind"] == kind for x in d["workouts"]) else None
    except workouts.WorkoutError as e:
        text, markup = query.message.text + f"\n\n⚠️ {e}", None
    except Exception as e:
        logger.error("Workout button failed", exc_info=True)
        text, markup = query.message.text + f"\n\n❌ Failed: {e}", None
    logger.info(f"Workout {kind} {day}: {action} from Telegram.")
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest:
        pass


async def on_today_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Push / Skip / Update / Remove under the morning message: acts, then redraws the message."""
    query = update.callback_query
    if not await button_allowed(update):
        return
    _, action, day, kind = query.data.split(":", 3)
    await query.answer({"push": "Sending to Intervals.icu...", "remove": "Removing...", "skip": "Skipped."}.get(action))
    note = None
    try:
        await asyncio.to_thread(workouts.act, day, kind, action)
    except workouts.WorkoutError as e:
        note = f"⚠️ {e}"
    except Exception as e:
        logger.error("Workout button failed", exc_info=True)
        note = f"❌ Failed: {e}"
    logger.info(f"Workout {kind} {day}: {action} from the morning message.")
    if day != _local_today().isoformat():
        return
    text, markup, _ = await _render_today(context.chat_data)
    try:
        await _send_or_edit(context.bot, query.message.chat_id, text, markup, query.message.message_id)
    except BadRequest as e:
        logger.warning(f"Redrawing the morning message failed: {e}")
    if note:
        await context.bot.send_message(query.message.chat_id, note)


async def cmd_briefing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info("Briefing requested via /briefing.")
    await deliver_briefing(context.bot, update.effective_chat.id, context.chat_data)


async def on_unauthorized(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    logger.warning(
        f"Ignoring Telegram update from unauthorized user id={user.id if user else '?'} "
        f"username={user.username if user else '?'}"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled Telegram bot error", exc_info=context.error)


async def job_heartbeat(context: ContextTypes.DEFAULT_TYPE):
    """Every minute, from the event loop: the heartbeat file the self-heal check reads (core/heal.py)
    and systemd's watchdog ping (core/watchdog.py) - a hung loop stops both and gets restarted."""
    from core import heal, watchdog
    try:
        await asyncio.to_thread(heal.beat)
    except OSError as e:
        logger.warning(f"Heartbeat not written: {e}")
    watchdog.ping()


async def post_init(application: Application):
    await application.bot.set_my_commands([BotCommand(c, menu) for _, c, _, menu, _ in COMMANDS])
    me = await application.bot.get_me()
    logger.info(f"Telegram bot @{me.username} is up (long polling).")


def main():
    setup_logging("telegram.log")
    env = load_env()

    token = env.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set in .env")
    allowed_ids = [int(x) for x in env.get("TELEGRAM_ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x]
    if not allowed_ids:
        raise SystemExit("TELEGRAM_ALLOWED_USER_IDS is not set in .env - refusing to run an open bot.")

    allowed = filters.User(user_id=allowed_ids)
    os.makedirs(STATE_DIR, exist_ok=True)
    persistence = PicklePersistence(filepath=PERSISTENCE_PATH)
    application = (Application.builder().bot(RecordingBot(token)).persistence(persistence)
                   .post_init(post_init).build())
    ALLOWED_IDS.update(allowed_ids)

    application.add_handler(CommandHandler(["start", "help"], cmd_help, filters=allowed))
    application.add_handler(CommandHandler("twin", cmd_twin, filters=allowed))
    application.add_handler(CommandHandler("kom", cmd_kom, filters=allowed))
    application.add_handler(CommandHandler("local", cmd_local, filters=allowed))
    application.add_handler(CommandHandler("claude", cmd_claude, filters=allowed))
    application.add_handler(CommandHandler("gemini", cmd_gemini, filters=allowed))
    application.add_handler(CommandHandler("strava", cmd_strava, filters=allowed))
    application.add_handler(CallbackQueryHandler(on_strava_button, pattern=r"^strava:"))
    application.add_handler(CallbackQueryHandler(on_next_session_button, pattern=r"^nextsession:"))
    application.add_handler(CallbackQueryHandler(on_feedback_button, pattern=r"^fb:"))
    application.add_handler(CommandHandler("reset", cmd_reset, filters=allowed))
    application.add_handler(CommandHandler("sync", cmd_sync, filters=allowed))
    application.add_handler(CommandHandler("briefing", cmd_briefing, filters=allowed))
    application.add_handler(CommandHandler("week", cmd_week, filters=allowed))
    application.add_handler(CommandHandler("progress", cmd_progress, filters=allowed))
    application.add_handler(CommandHandler("review", cmd_review, filters=allowed))
    application.add_handler(CommandHandler("weekly", cmd_weekly, filters=allowed))
    application.add_handler(CallbackQueryHandler(on_weekly_review_button, pattern=r"^wr:"))
    application.add_handler(CommandHandler("workout", cmd_workout, filters=allowed))
    application.add_handler(CommandHandler("gym", cmd_gym, filters=allowed))
    application.add_handler(CommandHandler("gear", cmd_gear, filters=allowed))
    application.add_handler(CallbackQueryHandler(on_gear_button, pattern=r"^gear:"))
    application.add_handler(CallbackQueryHandler(on_duplicate_button, pattern=r"^dup:"))
    application.add_handler(CallbackQueryHandler(on_kom_switch_button, pattern=r"^komsw:(start|pause|stop|on|off)$"))
    application.add_handler(CallbackQueryHandler(on_workout_button, pattern=r"^wo:"))
    application.add_handler(CallbackQueryHandler(on_today_button, pattern=r"^tp:"))
    application.add_handler(CallbackQueryHandler(on_amber_button, pattern=r"^ta:"))
    application.add_handler(MessageHandler(allowed & filters.TEXT & ~filters.COMMAND, on_message))
    application.add_handler(MessageHandler(~allowed, on_unauthorized))
    application.add_error_handler(on_error)

    hh, mm = (int(x) for x in (env.get("BRIEFING_TIME") or DEFAULT_BRIEFING_TIME).split(":"))
    briefing_at = dtime(hh, mm, tzinfo=LOCAL_TZ)
    global BRIEFING_CUTOFF
    ch, cm = (int(x) for x in (env.get("BRIEFING_CUTOFF") or DEFAULT_BRIEFING_CUTOFF).split(":"))
    BRIEFING_CUTOFF = max(dtime(ch, cm), dtime(hh, mm))
    application.job_queue.run_repeating(job_heartbeat, 60, first=1, name="heartbeat")
    application.job_queue.run_daily(job_midday_log, MIDDAY_LOG_TIME.replace(tzinfo=LOCAL_TZ), name="readiness-midday-log")
    for chat_id in allowed_ids:  # private chat id == user id
        application.job_queue.run_daily(job_briefing, briefing_at, chat_id=chat_id, name=f"briefing-{chat_id}")
        application.job_queue.run_daily(job_weekly_review, WEEKLY_REVIEW_TIME.replace(tzinfo=LOCAL_TZ),
                                        chat_id=chat_id, name=f"weekly-review-{chat_id}")
        # a restart during the morning wait picks the check up again (the daily job won't re-fire)
        now = datetime.now(LOCAL_TZ).time().replace(tzinfo=None)
        if dtime(hh, mm) <= now < dtime(12, 0) and not (today_plan.load() or {}).get("message"):
            application.job_queue.run_once(job_briefing, 60, chat_id=chat_id, name=f"briefing-retry-{chat_id}")
        application.job_queue.run_repeating(job_flush_held, 600, first=90, name="notify-held")
        application.job_queue.run_repeating(job_duplicates, 600, first=150, chat_id=chat_id, name=f"duplicates-{chat_id}")
        application.job_queue.run_repeating(job_today_check, TODAY_CHECK_MINUTES * 60, first=120,
                                            chat_id=chat_id, name=f"today-check-{chat_id}")
        application.job_queue.run_repeating(job_session_feedback, FEEDBACK_EVERY_MINUTES * 60, first=60,
                                            chat_id=chat_id, name=f"feedback-{chat_id}")
    logger.info(f"Morning check daily from {briefing_at:%H:%M} {LOCAL_TZ.key}: check-in, then today's plan once "
                f"last night's data is in and the check-in answered (cutoff {BRIEFING_CUTOFF:%H:%M}); today's plan "
                f"re-checked every {TODAY_CHECK_MINUTES} min; readiness logged at {MIDDAY_LOG_TIME:%H:%M}; "
                f"session feedback checked every {FEEDBACK_EVERY_MINUTES} min.")

    logger.info(f"Starting Telegram bot for {len(allowed_ids)} allowed user(s)...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
