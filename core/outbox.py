"""
Every Telegram message the athlete gets, wherever it was sent from, so the coach knows what it sent
when the athlete answers. (2026-12-03: a device-check notification from scripts/check_health.py said
"no overnight HRV for 5 nights"; the athlete asked "why only now, after 5 nights?" and the coach
answered with no idea what "this message" was - only the chat dialog was in its memory, and the
morning message only until the conversation went idle.)

- Who records: the bot's own sends and edits (telegram_bot.RecordingBot: chat answers, the morning
  message, the check-in, feedback questions, plan changes), the ai-coach scripts
  (core/notify.notify_telegram) and the KOM service (/opt/kom, kom/notify.py writes the same lines).
- Where: state/telegram_outbox/<UTC date>.jsonl, one JSON line per message or edit:
  {at, chat_id, message_id, source, text}. Append-only - several processes write - and files older
  than KEEP_DAYS are deleted.
- What the coach gets with each message (context()): the message the athlete replied to, if they
  used Telegram's Reply (its text comes with the update, so it works for any message, however old),
  and the notifications of the last RECENT_HOURS (not the chat answers: those are in the dialog
  history). See core/history.split_state.
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger("AI_COACH_V1.outbox")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTBOX_DIR = os.environ.get("TELEGRAM_OUTBOX_DIR") or os.path.join(ROOT, "state", "telegram_outbox")
KEEP_DAYS = 3
RECENT_HOURS = 12
MAX_RECENT = 5             # notifications shown with a message
PER_MESSAGE_CHARS = 1500   # each one cut to this
REPLY_CHARS = 3500         # the message replied to
TOTAL_CHARS = 6000         # all notifications together (the oldest go first)
LOCAL_TZ = ZoneInfo("Europe/Bratislava")
CHAT = "chat"              # source of the coach's answers in the dialog (already in the history)

SOURCE_LABELS = {
    "bot": "coach bot", CHAT: "coach bot, chat answer", "kom": "KOM service",
    "check_health": "device / health check", "check_intervals_sync": "Intervals.icu sync check",
    "check_intervals_api": "Intervals.icu API check", "update_plan": "weekly plan update",
    "backup": "backup", "backfill_strava_history": "Strava backfill",
}


def record(chat_id, message_id, text: str | None, source: str = "bot", at: datetime | None = None):
    """Appends one sent (or edited) message. Never raises: a failed log must not stop a send."""
    if not text:
        return
    at = at or datetime.now(timezone.utc)
    line = json.dumps({"at": at.isoformat(timespec="seconds"), "chat_id": str(chat_id),
                       "message_id": message_id, "source": source, "text": text}, ensure_ascii=False)
    try:
        os.makedirs(OUTBOX_DIR, exist_ok=True)
        with open(os.path.join(OUTBOX_DIR, f"{at.astimezone(timezone.utc):%Y-%m-%d}.jsonl"), "a") as f:
            f.write(line + "\n")
        _prune(at)
    except OSError as e:
        logger.warning(f"Telegram outbox not written: {e}")


def _prune(now: datetime):
    cutoff = f"{now - timedelta(days=KEEP_DAYS):%Y-%m-%d}"
    for name in os.listdir(OUTBOX_DIR):
        if name.endswith(".jsonl") and name[:10] < cutoff:
            try:
                os.remove(os.path.join(OUTBOX_DIR, name))
            except OSError:
                pass


def load(chat_id, since: datetime) -> list[dict]:
    """The messages sent to `chat_id` since `since`, oldest first; an edited message once, with its
    latest text (`edited` when it changed)."""
    chat_id, by_id, out = str(chat_id), {}, []
    day = since.astimezone(timezone.utc).date()
    while day <= datetime.now(timezone.utc).date():
        try:
            with open(os.path.join(OUTBOX_DIR, f"{day:%Y-%m-%d}.jsonl")) as f:
                lines = f.readlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                e = json.loads(line)
                at = datetime.fromisoformat(e["at"])
            except (ValueError, KeyError):
                continue
            if e.get("chat_id") != chat_id or at < since:
                continue
            e["at"] = at
            key = e.get("message_id")
            if key is not None and key in by_id:      # an edit: same message, newer text
                first = by_id[key]
                first.update(text=e["text"], edited=e["at"])
                continue
            if key is not None:
                by_id[key] = e
            out.append(e)
        day += timedelta(days=1)
    return out


def find(chat_id, message_id) -> dict | None:
    """One sent message of the last KEEP_DAYS, or None."""
    since = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    return next((e for e in load(chat_id, since) if e.get("message_id") == message_id), None)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + " [...]"


def _when(at: datetime) -> str:
    local = at.astimezone(LOCAL_TZ)
    today = datetime.now(LOCAL_TZ).date()
    return f"{local:%H:%M}" if local.date() == today else f"{local:%a %d.%m. %H:%M}"


def _label(e: dict) -> str:
    source = SOURCE_LABELS.get(e.get("source"), e.get("source") or "unknown")
    edited = f", updated {_when(e['edited'])}" if e.get("edited") else ""
    return f"{_when(e['at'])} · {source}{edited}"


def context(chat_id, reply_to: dict | None = None, now: datetime | None = None) -> str | None:
    """What the coach should see with the athlete's next message, or None. `reply_to`
    ({message_id, text, from_bot}) is the message the athlete replied to with Telegram's Reply."""
    now = now or datetime.now(timezone.utc)
    recent = [e for e in load(chat_id, now - timedelta(hours=RECENT_HOURS)) if e.get("source") != CHAT]
    if reply_to:
        recent = [e for e in recent if e.get("message_id") != reply_to.get("message_id")]
    recent = recent[-MAX_RECENT:]
    blocks, used = [], 0
    for e in reversed(recent):                     # newest first, so the oldest are the ones cut
        block = f"--- {_label(e)} ---\n{_clip(e['text'], PER_MESSAGE_CHARS)}"
        if used + len(block) > TOTAL_CHARS:
            break
        blocks.insert(0, block)
        used += len(block)
    parts = []
    if blocks:
        parts.append(f"[Telegram messages the athlete got from you in the last {RECENT_HOURS} h outside this chat "
                     "(notifications, the morning message, check-ins; oldest first). Their message may be about "
                     "one of them - you sent these, so never say you can't see them:]\n" + "\n\n".join(blocks))
    if reply_to and reply_to.get("text"):
        sent = find(chat_id, reply_to.get("message_id")) if reply_to.get("from_bot") else None
        who = (f"this message you sent ({_label(sent)})" if sent
               else "this message you sent" if reply_to.get("from_bot") else "their own earlier message")
        parts.append(f"[The athlete is replying (Telegram's Reply) to {who}:]\n"
                     + _clip(reply_to["text"], REPLY_CHARS)
                     + (f"\n[The part they quoted:] {reply_to['quote']}" if reply_to.get("quote") else ""))
    return "\n\n".join(parts) or None


def with_context(question: str, notices: str | None) -> str:
    """The question as the agents see it: the notifications first, then the athlete's message."""
    return f"{notices}\n\n[The athlete's message:]\n{question}" if notices else question
