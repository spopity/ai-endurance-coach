#!/usr/bin/env python3
"""
Self-check (core/selfcheck.py): does every place show the same, sane plan?

    venv/bin/python scripts/self_check.py              # check, print, exit 1 on a problem
    venv/bin/python scripts/self_check.py --notify     # + Telegram for problems not reported yet
    venv/bin/python scripts/self_check.py --record NAME --note "why"   # keep today as a test day

Runs at 21:00 (ai-coach-selfcheck.timer, with --notify) and after every commit (deploy/post-commit).
A problem is recorded as a replayable day (core/replay.py, state/golden/auto-<date>-<time>/), so the
fix can be tested on exactly that day (tests/test_golden_days.py). Run it as coach.
"""
import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import replay, selfcheck  # noqa: E402
from core.db import load_env  # noqa: E402
from core.notify import notify_telegram  # noqa: E402
from logging_config import setup_logging  # noqa: E402

logger = logging.getLogger("AI_COACH_V1.selfcheck")

STATE_DIR = os.path.join(ROOT, "state", "selfcheck")
LAST = os.path.join(STATE_DIR, "last.json")
MAX_AUTO = 20   # automatic recordings kept


def _key(p: dict) -> str:
    return f"{p['check']}|{p.get('day')}|{p['text']}"


def _load_last() -> dict:
    try:
        with open(LAST) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_last(data: dict):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = LAST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, default=str)
    os.replace(tmp, LAST)


def _prune_auto():
    autos = [p for p in replay.recordings() if os.path.basename(p).startswith("auto-")]
    for p in autos[:-MAX_AUTO]:
        import shutil
        shutil.rmtree(p, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", action="store_true", help="Telegram for new problems")
    ap.add_argument("--record", metavar="NAME", help="record today as a replayable test day")
    ap.add_argument("--note", default="", help="with --record: what the day shows")
    args = ap.parse_args()
    setup_logging("selfcheck.log")
    at = datetime.now(timezone.utc)

    if args.record:
        path = replay.record(args.record, args.note, at=at)
        result = json.load(open(os.path.join(path, "meta.json")))["result"]
        print(f"Recorded {path}")
    else:
        result = selfcheck.run(at)
    print(selfcheck.text(result))
    for p in result["problems"]:
        logger.warning(f"Self-check problem: {p['check']} {p.get('day') or ''}: {p['text']}")
    for n in result["notices"]:
        logger.info(f"Self-check notice: {n['check']} {n.get('day') or ''}: {n['text']}")
    if not result["problems"]:
        logger.info(f"Self-check OK ({len(result['checked'])} checks).")

    last = _load_last()
    reported = set(last.get("reported", []))
    keys = {_key(p) for p in result["problems"] + result["notices"]}
    new = {"problems": [p for p in result["problems"] if _key(p) not in reported],
           "notices": [n for n in result["notices"] if _key(n) not in reported]}
    if result["problems"] and new["problems"] and not args.record:
        try:
            name = f"auto-{at.astimezone(selfcheck_tz()):%Y-%m-%d-%H%M}"
            path = replay.record(name, "self-check problem: " + "; ".join(p["check"] for p in new["problems"]), at=at)
            logger.info(f"Problem day recorded: {path}")
            _prune_auto()
        except Exception:
            logger.error("Recording the problem day failed", exc_info=True)
    if args.notify and (new["problems"] or new["notices"]):
        notify_telegram(load_env(), selfcheck.text({**result, **new}), source="selfcheck")
        reported |= keys
    _save_last({"at": result["at"], "problems": result["problems"], "notices": result["notices"],
                # what is still open stays reported (no repeat); what went away may alert again later
                "reported": sorted(reported & keys)})
    return 1 if result["problems"] else 0


def selfcheck_tz():
    from core.schedule import TZ
    return TZ


if __name__ == "__main__":
    sys.exit(main())
