"""
Every chat turn, Telegram and dashboard, kept in chat_log (2026-12-19: the dashboard's jobs are kept
48 h, the Telegram dialog only in memory, and the coach sees the last 6 messages - so "what did you
tell me about the CS test last week?" had no answer). The coach searches it with the
search_past_conversations tool.

record() never raises: a turn is answered whether or not it could be logged.
"""
import logging
from datetime import date, timedelta

from core.db import get_connection
from core.overview import query

logger = logging.getLogger("AI_COACH_V1.chat_log")

MAX_TEXT = 20000
SEARCH_MAX = 15
SNIPPET = 700


def record(channel: str, question: str, answer: str, agent: str | None = None, model: str | None = None):
    if not (question or "").strip() or not (answer or "").strip():
        return
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO chat_log (channel, agent, model, question, answer) VALUES (%s, %s, %s, %s, %s);",
                            (channel, agent, model, question[:MAX_TEXT], answer[:MAX_TEXT]))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"Chat turn not logged: {e}")


def _snippet(text: str, words: list[str]) -> str:
    """The part of `text` around the first matching word."""
    if len(text) <= SNIPPET:
        return text
    low = text.lower()
    at = min((i for w in words if (i := low.find(w.lower())) >= 0), default=0)
    start = max(0, at - SNIPPET // 3)
    return ("..." if start else "") + text[start:start + SNIPPET] + "..."


def search(text: str = "", start_date: str | None = None, end_date: str | None = None, limit: int = 8) -> str:
    """Past chat turns (newest first) whose question or answer contains every word of `text`."""
    words = [w for w in (text or "").split() if len(w) > 1][:6]
    where, params = [], []
    for w in words:
        where.append("(question ILIKE %s OR answer ILIKE %s)")
        params += [f"%{w}%", f"%{w}%"]
    try:
        if start_date:
            where.append("at >= %s")
            params.append(date.fromisoformat(start_date))
        if end_date:
            where.append("at < %s")
            params.append(date.fromisoformat(end_date) + timedelta(days=1))
    except ValueError:
        return "Dates must be YYYY-MM-DD."
    limit = max(1, min(int(limit or 8), SEARCH_MAX))
    rows = query(f"""SELECT at, channel, agent, question, answer, count(*) OVER () AS total FROM chat_log
                     {"WHERE " + " AND ".join(where) if where else ""} ORDER BY at DESC LIMIT %s;""",
                 (*params, limit))
    if not rows:
        first = query("SELECT min(at) AS at FROM chat_log;")[0]["at"]
        since = f" (conversations are kept since {first:%Y-%m-%d})" if first else ""
        return f"No past conversation matches{since}."
    out = [f"{rows[0]['total']} past turns match (newest {len(rows)}):"]
    for r in rows:
        out.append(f"--- {r['at']:%Y-%m-%d %H:%M} ({r['channel']}, {r['agent'] or '?'})\n"
                   f"Athlete: {_snippet(r['question'], words)}\nCoach: {_snippet(r['answer'], words)}")
    return "\n".join(out)
