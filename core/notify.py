"""Plain Telegram notifications for scripts and timers that run outside the bot process. Each one
is recorded in the Telegram outbox (core/outbox.py), so the coach knows about it when the athlete
answers; the source is the script's name (e.g. check_health).

Quiet hours (2026-12-08, the athlete's rule: no notifications at night): from QUIET_FROM to QUIET_UNTIL
local time a notification is held in state/notify_held.jsonl, not sent. flush_held() sends what was
held as one message once the night is over - from the Telegram bot every 10 minutes, and before the
next notification of the day."""
import json
import logging
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from core import outbox

logger = logging.getLogger("AI_COACH_V1.notify")

TZ = ZoneInfo("Europe/Bratislava")
QUIET_FROM, QUIET_UNTIL = 22, 7
HELD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "notify_held.jsonl")


def quiet(now: datetime | None = None) -> bool:
    h = (now or datetime.now(TZ)).astimezone(TZ).hour
    return h >= QUIET_FROM or h < QUIET_UNTIL


def _source(source: str | None) -> str:
    return source or os.path.splitext(os.path.basename(sys.argv[0] or "script"))[0]


def flush_held(env: dict | None = None, now: datetime | None = None) -> int:
    """Sends what was held overnight as one message (nothing during quiet hours). Returns how many."""
    if quiet(now) or not os.path.exists(HELD):
        return 0
    tmp = f"{HELD}.{os.getpid()}.sending"
    try:
        os.replace(HELD, tmp)        # atomic: a second flusher finds nothing
    except FileNotFoundError:
        return 0
    with open(tmp) as f:
        held = [json.loads(line) for line in f if line.strip()]
    os.remove(tmp)
    if not held:
        return 0
    if env is None:
        from core.db import load_env
        env = load_env()
    body = "\n\n".join(f"[{datetime.fromisoformat(h['at']).astimezone(TZ):%H:%M}] {h['text']}" for h in held)
    _send(env, "🌙 Overnight\n\n" + body, "+".join(sorted({h["source"] for h in held})))
    return len(held)


def notify_telegram(env: dict, text: str, source: str | None = None):
    if quiet():
        os.makedirs(os.path.dirname(HELD), exist_ok=True)
        with open(HELD, "a") as f:
            f.write(json.dumps({"at": datetime.now(TZ).isoformat(timespec="minutes"), "source": _source(source),
                                "text": text[:3000]}) + "\n")
        logger.info(f"Notification held until {QUIET_UNTIL}:00 (quiet hours): {text[:80]!r}")
        return
    flush_held(env)
    _send(env, text, _source(source))


def _send(env: dict, text: str, source: str):
    token = env.get("TELEGRAM_BOT_TOKEN")
    ids = [x for x in env.get("TELEGRAM_ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x]
    if not token or not ids:
        logger.warning("Telegram not configured - skipping notification.")
        return
    for chat_id in ids:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text[:4000]},
                timeout=30,
            )
            resp.raise_for_status()
            sent = resp.json().get("result") or {}
            outbox.record(chat_id, sent.get("message_id"), sent.get("text") or text[:4000], source)
        except Exception as e:
            logger.error(f"Telegram notification to {chat_id} failed: {e}")
