"""The Telegram outbox (core/outbox.py): the coach sees the notifications it sent and the message
the athlete replied to, not only the chat dialog."""
from datetime import datetime, timedelta, timezone

from langchain_core.messages import HumanMessage

from core import outbox as O
from core.history import split_state

NOW = datetime.now(timezone.utc)
DEVICES = ("Please check your devices:\n⌚ Your watch has recorded no overnight HRV for 5 nights "
           "(since 29 Nov) - did you wear it to sleep?")


def test_a_notification_from_a_script_is_in_the_coachs_context():
    """2026-12-03: "Why do I get this message only now?" was answered with 0 prior messages."""
    O.record(1, 501, DEVICES, "check_health", at=NOW - timedelta(minutes=5))
    text = O.context(1, now=NOW)
    assert "device / health check" in text and "no overnight HRV for 5 nights" in text
    assert "never say you can't see them" in text


def test_chat_answers_stay_in_the_history_not_the_notices():
    O.record(1, 600, "Here is why your ride is 55 min...", O.CHAT, at=NOW - timedelta(minutes=10))
    O.record(1, 601, "☀️ Morning check-in - how do you feel?", "bot", at=NOW - timedelta(minutes=9))
    text = O.context(1, now=NOW)
    assert "Morning check-in" in text and "why your ride is 55 min" not in text


def test_an_edited_message_shows_once_with_its_latest_text():
    O.record(1, 700, "🎯 Today: Endurance ride 65 min", "bot", at=NOW - timedelta(hours=2))
    O.record(1, 700, "🎯 Today - updated (v2): Endurance ride 45 min", "bot", at=NOW - timedelta(hours=1))
    entries = O.load(1, NOW - timedelta(hours=3))
    assert len(entries) == 1 and "45 min" in entries[0]["text"] and entries[0]["edited"]
    assert "updated" in O.context(1, now=NOW) and "65 min" not in O.context(1, now=NOW)


def test_old_and_other_chats_messages_are_left_out():
    O.record(1, 800, "yesterday's alert", "kom", at=NOW - timedelta(hours=O.RECENT_HOURS + 1))
    O.record(2, 801, "someone else's alert", "kom", at=NOW - timedelta(minutes=1))
    assert O.context(1, now=NOW) is None


def test_a_reply_brings_the_replied_message_even_when_it_is_old():
    O.record(1, 900, "KOM within reach: Kamzik climb, 2 s off", "kom", at=NOW - timedelta(days=2))
    target = {"message_id": 900, "text": "KOM within reach: Kamzik climb, 2 s off", "from_bot": True}
    text = O.context(1, target, now=NOW)
    assert "replying (Telegram's Reply) to this message you sent" in text and "KOM service" in text
    assert "Kamzik climb" in text
    assert "[The part they quoted:] 2 s off" in O.context(1, {**target, "quote": "2 s off"}, now=NOW)


def test_the_notices_keep_the_newest_within_the_budget():
    for i in range(8):
        O.record(1, 1000 + i, f"note {i} " + "x" * 1400, "bot", at=NOW - timedelta(minutes=60 - i))
    text = O.context(1, now=NOW)
    assert "note 7" in text and "note 2" not in text and len(text) < O.TOTAL_CHARS + 600


def test_every_agent_sees_the_notices_but_the_router_routes_on_the_question():
    state = {"messages": [HumanMessage(content="why only now?")], "notices": O.context(1, now=NOW) or "[x]"}
    O.record(1, 501, DEVICES, "check_health", at=NOW - timedelta(minutes=5))
    state["notices"] = O.context(1, now=NOW)
    _, question = split_state(state)
    assert "no overnight HRV" in question and question.endswith("[The athlete's message:]\nwhy only now?")
    assert split_state(state, notices=False)[1] == "why only now?"
