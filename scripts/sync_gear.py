#!/usr/bin/env python3
"""
Gear from Strava (core/gear.py): the gear on each activity and each item's total, then one Telegram
per shoe / chain / tyres that reached a new level.

    venv/bin/python scripts/sync_gear.py               # sync + print the status
    venv/bin/python scripts/sync_gear.py --full        # the whole Strava history (~1 request per 200)
    venv/bin/python scripts/sync_gear.py --notify      # + Telegram for what's newly due
    venv/bin/python scripts/sync_gear.py --link ALIAS MAIN    # two Strava entries, one bike (--link ALIAS - undoes)
    venv/bin/python scripts/sync_gear.py --record GEAR chain|tyres YYYY-MM-DD [checked]

Runs at 18:30 (ai-coach-gear.timer, with --notify) - never at night. Run it as coach.
"""
import argparse
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core import gear  # noqa: E402
from core.api_log import trigger  # noqa: E402
from core.db import load_env  # noqa: E402
from core.notify import notify_telegram  # noqa: E402
from logging_config import setup_logging  # noqa: E402

logger = logging.getLogger("AI_COACH_V1.gear")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="the whole Strava history")
    ap.add_argument("--notify", action="store_true", help="Telegram for what's newly due")
    ap.add_argument("--link", nargs=2, metavar=("ALIAS", "MAIN"), help="count ALIAS's rides on MAIN ('-' undoes)")
    ap.add_argument("--record", nargs="+", metavar="ARG", help="GEAR chain|tyres YYYY-MM-DD [checked]")
    args = ap.parse_args()
    setup_logging("gear.log")
    if args.link:
        gear.link(args.link[0], None if args.link[1] == "-" else args.link[1])
    if args.record:
        from datetime import date
        gid, part, day = args.record[:3]
        gear.record(gid, part, date.fromisoformat(day), args.record[3] if len(args.record) > 3 else "replaced")
    if args.link or args.record:
        print(gear.text())
        return 0
    try:
        with trigger("gear"):
            gear.sync(full=args.full)
    except Exception:
        logger.error("Gear sync failed - using what is stored", exc_info=True)
    items = gear.status()
    print(gear.text(items))
    lines = gear.due(items, mark=args.notify)
    if args.notify and lines:
        notify_telegram(load_env(), "🔧 Gear check\n" + "\n".join(lines) + "\n\nDone it? /gear records it.",
                        source="gear")
    return 0


if __name__ == "__main__":
    sys.exit(main())
