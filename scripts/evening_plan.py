#!/usr/bin/env python3
"""
Tomorrow's workouts on Intervals.icu the evening before (core/evening.py).

    venv/bin/python scripts/evening_plan.py             # lock tomorrow, push, print
    venv/bin/python scripts/evening_plan.py --notify    # + the Telegram line

Runs at 21:05 (ai-coach-evening.timer, with --notify), after the 21:00 self-check. Run it as coach.
"""
import argparse
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core import evening  # noqa: E402
from core.db import load_env  # noqa: E402
from core.notify import notify_telegram  # noqa: E402
from logging_config import setup_logging  # noqa: E402

logger = logging.getLogger("AI_COACH_V1.evening")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", action="store_true", help="send the Telegram line")
    args = ap.parse_args()
    setup_logging("evening.log")
    try:
        out = evening.run()
    except Exception as e:
        logger.error("Evening plan failed", exc_info=True)
        if args.notify:
            notify_telegram(load_env(), f"❌ Tomorrow's workout couldn't be sent tonight ({e}). "
                                        "It goes to Intervals.icu after the morning check.", source="evening")
        return 1
    print(out["text"] or f"{out['date']}: nothing to send.")
    if args.notify and out["text"]:
        notify_telegram(load_env(), out["text"], source="evening")
    return 1 if out["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
