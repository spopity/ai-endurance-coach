"""Dashboard chat turns run as jobs (core/chat_jobs.py): a dropped connection - a phone's screen
turning off - doesn't lose the answer; the page picks it up from where it stopped."""
import asyncio

import pytest

from core import chat_jobs as J


@pytest.fixture(autouse=True)
def fake_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(J, "STATE_DIR", str(tmp_path / "chat_jobs"))
    monkeypatch.setattr(J, "JOBS", {})
    gate = {"open": None}

    async def stream_reply(message, history, agent, local_only, use_claude):
        yield {"type": "status", "content": "Engaging AI Coach..."}
        await gate["open"].wait()                      # the coach is still thinking
        yield {"type": "final", "agent": "ai_coach", "model": "claude", "content": f"Answer to {message}"}
        yield {"type": "end"}
    monkeypatch.setattr(J, "stream_reply", stream_reply)
    from core import chat_log
    gate["logged"] = []
    monkeypatch.setattr(chat_log, "record", lambda *a: gate["logged"].append(a))   # never the real database
    return gate


async def take(job, after=0, n=None):
    out = []
    async for e in J.follow(job, after):
        out.append(e)
        if n and len(out) == n:
            break
    return out


def test_the_answer_finishes_without_the_page_and_is_picked_up_later(fake_turn):
    async def scenario():
        fake_turn["open"] = asyncio.Event()
        job = J.start("why 55 min?", [], None, False, True, "abc123")
        first = await take(job, n=1)                    # the page got one event, then the screen went off
        assert first[0]["i"] == 0 and first[0]["job"] == "abc123"
        fake_turn["open"].set()                         # nobody listening: the coach finishes anyway
        await job.task
        rest = await take(J.get("abc123"), after=1)     # screen on again: the rest from event 1
        return rest
    rest = asyncio.run(scenario())
    assert [e["type"] for e in rest] == ["final", "end"] and rest[0]["content"] == "Answer to why 55 min?"


def test_a_finished_answer_survives_a_dashboard_restart(fake_turn):
    async def scenario():
        fake_turn["open"] = asyncio.Event()
        fake_turn["open"].set()
        job = J.start("q", [], None, False, False, "restart1")
        await job.task
    asyncio.run(scenario())
    J.JOBS.clear()                                      # the process restarted
    job = J.get("restart1")
    assert job and job.done and any(e["type"] == "final" for e in job.events)
    assert J.get("nope") is None and J.get("../etc") is None


def test_a_resent_request_follows_the_running_answer(fake_turn):
    async def scenario():
        fake_turn["open"] = asyncio.Event()
        a = J.start("q", [], None, False, False, "same1")
        b = J.start("q", [], None, False, False, "same1")
        fake_turn["open"].set()
        await a.task
        return a, b
    a, b = asyncio.run(scenario())
    assert a is b and sum(e["type"] == "final" for e in a.events) == 1


def test_stop_cancels_the_answer(fake_turn):
    async def scenario():
        fake_turn["open"] = asyncio.Event()
        job = J.start("q", [], None, False, False, "stop1")
        await take(job, n=1)
        assert J.cancel("stop1")
        await asyncio.gather(job.task, return_exceptions=True)
        return await take(job)
    events = asyncio.run(scenario())
    assert events[-1]["type"] == "end" and any(e.get("content") == "Stopped." for e in events)


def test_a_turn_that_hangs_is_stopped_after_the_limit(fake_turn, monkeypatch):
    """Self-heal (2026-12-19): a hung model call doesn't leave the chat spinning forever."""
    monkeypatch.setattr(J, "MAX_MINUTES", 0.001)   # 60 ms

    async def scenario():
        fake_turn["open"] = asyncio.Event()           # never opened: the coach hangs
        job = J.start("hello", [], None, False, True, "hang1")
        return await take(job)
    events = asyncio.run(scenario())
    assert events[-1]["type"] == "end"
    assert events[-2]["agent"] == "error" and "stopped" in events[-2]["content"]


def test_a_finished_turn_is_kept_in_the_chat_log(fake_turn):
    async def scenario():
        fake_turn["open"] = asyncio.Event()
        fake_turn["open"].set()
        job = J.start("what did the CS test say?", [], None, False, True, "log1")
        await job.task
    asyncio.run(scenario())
    assert fake_turn["logged"] == [("dashboard", "what did the CS test say?", "Answer to what did the CS test say?",
                                    "ai_coach", "claude")]
