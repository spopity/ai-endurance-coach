"""Every chat turn kept (core/chat_log.py): the coach can find what was said beyond the last 6 messages."""
from core import chat_log as C


def test_snippet_shows_the_part_around_the_match():
    text = "x" * 2000 + " the CS test was not all-out " + "y" * 2000
    s = C._snippet(text, ["CS"])
    assert "CS test" in s and s.startswith("...") and len(s) < C.SNIPPET + 10
    assert C._snippet("short", ["a"]) == "short"


def test_an_empty_turn_is_not_logged_and_a_database_error_never_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(C, "get_connection", lambda: calls.append(1) or (_ for _ in ()).throw(OSError("down")))
    C.record("telegram", "", "answer")
    assert not calls
    C.record("telegram", "q", "a")              # logged as a warning, the turn is answered anyway
    assert calls == [1]
