"""Plain Telegram notifications for scripts and timers that run outside the bot process. Each one
is recorded in the Telegram outbox (core/outbox.py), so the coach knows about it when the athlete
answers; the source is the script's name (e.g. check_health)."""
import logging
import os
import sys

import requests

from core import outbox

logger = logging.getLogger("AI_COACH_V1.notify")


def notify_telegram(env: dict, text: str, source: str | None = None):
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
            outbox.record(chat_id, sent.get("message_id"), sent.get("text") or text[:4000],
                          source or os.path.splitext(os.path.basename(sys.argv[0] or "script"))[0])
        except Exception as e:
            logger.error(f"Telegram notification to {chat_id} failed: {e}")
