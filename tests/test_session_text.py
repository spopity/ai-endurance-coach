"""2026-12-18: a pinned part the coach wrote as "Gym - heavy legs: Squat ..." read
"Gym - heavy legs: Gym - heavy legs: Squat ..." on the dashboard (recorded: 2026-12-18-pinned-title-twice)."""
from core.schedule import detail_text, session_text
from core.selfcheck import repeated_title

PINNED = {"title": "Gym - heavy legs", "detail": "Gym - heavy legs: Squat or trap-bar deadlift, 3-4 sets of 4-8 reps"}


def test_title_said_once():
    assert session_text(PINNED) == "Gym - heavy legs: Squat or trap-bar deadlift, 3-4 sets of 4-8 reps"
    assert session_text(PINNED, " (pinned)") == "Gym - heavy legs (pinned): Squat or trap-bar deadlift, 3-4 sets of 4-8 reps"
    assert detail_text({"title": "gym - HEAVY legs", "detail": PINNED["detail"]}).startswith("Squat")


def test_other_details_untouched():
    s = {"title": "CS test (run)", "detail": "CS test (critical speed, ~60 min): 15 min easy"}
    assert detail_text(s) == s["detail"]
    assert detail_text({"title": "Easy ride", "detail": "Easy ride:"}) == "Easy ride:"   # nothing would be left
    assert session_text({"title": "Long ride", "detail": "150 min Z2"}) == "Long ride: 150 min Z2"


def test_selfcheck_catches_the_old_text():
    old = f"{PINNED['title']}: {PINNED['detail']}"
    assert repeated_title(old) == "Gym - heavy legs: Gym - heavy legs:"
    assert repeated_title("Fri 18.12. - CS test (run): CS test (critical speed): ... + " + old)
    assert repeated_title(session_text(PINNED)) is None
    assert repeated_title("Bike quality: Sweet spot 3x10 min, Long ride: 150 min") is None
