"""Gemini out of credits (19.12.2026): text falls back to Claude; a note posted without its comment is retried."""
from core import llm, strava_notes


class _Broken:
    def invoke(self, prompt):
        raise RuntimeError("402 RESOURCE_EXHAUSTED: Your prepayment credits are depleted")


def test_write_text_falls_back_to_claude(monkeypatch, tmp_path):
    import core.claude_agent as ca
    monkeypatch.setattr(llm, "GEMINI_DOWN_PATH", str(tmp_path / "gemini_down.json"))
    monkeypatch.setattr(llm, "gemini_llm", lambda c, t: _Broken())
    seen = {}
    monkeypatch.setattr(ca, "ask_claude", lambda comp, system, tools, prior, q: seen.update(q=q, tools=tools) or "Nice ride.")
    assert llm.write_text("strava_note_writer", "prompt", 0.6) == "Nice ride."
    assert seen == {"q": "prompt", "tools": []}
    assert llm.gemini_down()   # a credits error switches to Claude for a while


def test_gemini_skipped_while_down_then_tried_again(monkeypatch, tmp_path):
    import time
    import core.claude_agent as ca
    monkeypatch.setattr(llm, "GEMINI_DOWN_PATH", str(tmp_path / "gemini_down.json"))
    llm._mark_gemini_down("402 RESOURCE_EXHAUSTED")
    called = []
    monkeypatch.setattr(llm, "gemini_llm", lambda c, t: called.append(c) or _Broken())
    monkeypatch.setattr(ca, "ask_claude", lambda *a: "from Claude")
    assert llm.write_text("x", "p", 0) == "from Claude" and called == []
    assert not llm.gemini_down(now=time.time() + llm.GEMINI_DOWN_MIN * 60 + 1)


def test_other_gemini_errors_dont_switch(monkeypatch, tmp_path):
    import core.claude_agent as ca

    class _Timeout:
        def invoke(self, prompt):
            raise TimeoutError("read timed out")
    monkeypatch.setattr(llm, "GEMINI_DOWN_PATH", str(tmp_path / "gemini_down.json"))
    monkeypatch.setattr(llm, "gemini_llm", lambda c, t: _Timeout())
    monkeypatch.setattr(ca, "ask_claude", lambda *a: "ok")
    assert llm.write_text("x", "p", 0) == "ok" and not llm.gemini_down()


def test_has_comment():
    facts = "🎯 Long ride\n⚡ 2h36\n— AI Coach"
    assert not strava_notes.has_comment(facts)
    assert strava_notes.has_comment("🎯 Long ride\n⚡ 2h36\n\nSolid ride.\n— AI Coach")
    assert not strava_notes.has_comment(None)


def test_facts_only_note_not_reposted_while_no_model(monkeypatch):
    a = {"external_id": "i1", "strava_id": "9", "strava_note": "🎯 Ride\n— AI Coach", "id": 1}
    monkeypatch.setattr(strava_notes.strava, "get_activity", lambda tok, sid: {"description": a["strava_note"]})
    monkeypatch.setattr(strava_notes, "build_note", lambda a: "🎯 Ride\n— AI Coach")
    posted = []
    monkeypatch.setattr(strava_notes, "publish_note", lambda *x, **k: posted.append(x))
    assert "will retry" in strava_notes.post_note(a, "tok")
    assert posted == []


def test_api_problem_stays_open_until_a_successful_call(monkeypatch):
    import importlib.util, os
    spec = importlib.util.spec_from_file_location(
        "check_health", os.path.join(os.path.dirname(__file__), "..", "scripts", "check_health.py"))
    H = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(H)
    monkeypatch.setattr(H, "query", lambda sql, p: [{"recovered": False}])
    assert H.still_failing("auth:gemini") and H.still_failing("errors:gemini")
    assert not H.still_failing("watch:hrv")
    monkeypatch.setattr(H, "query", lambda sql, p: [{"recovered": True}])
    assert not H.still_failing("auth:gemini")


def test_agent_in_gemini_mode_switches_to_claude_on_quota(monkeypatch, tmp_path):
    import core.claude_agent as ca
    monkeypatch.setattr(llm, "GEMINI_DOWN_PATH", str(tmp_path / "gemini_down.json"))
    monkeypatch.setattr(ca, "configured", lambda: True)
    monkeypatch.setattr(ca, "ask_claude", lambda comp, sp, tools, prior, q: f"claude:{comp}:{len(tools)}")

    def gemini():
        raise RuntimeError("Error calling model (RESOURCE_EXHAUSTED): 402 credits are depleted")
    assert ca.gemini_or_claude("ai_coach", "sys", [1, 2], [], "q", gemini) == "claude:ai_coach:2"
    assert llm.gemini_down()
    assert ca.gemini_or_claude("ai_coach", "sys", [], [], "q", lambda: "gemini") == "claude:ai_coach:0"   # skipped now


def test_agent_other_gemini_errors_still_raise(monkeypatch, tmp_path):
    import pytest
    import core.claude_agent as ca
    monkeypatch.setattr(llm, "GEMINI_DOWN_PATH", str(tmp_path / "gemini_down.json"))
    monkeypatch.setattr(ca, "configured", lambda: True)

    def gemini():
        raise ValueError("bad tool call")
    with pytest.raises(ValueError):
        ca.gemini_or_claude("ai_coach", "sys", [], [], "q", gemini)
