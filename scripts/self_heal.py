#!/usr/bin/env python3
"""
Self-heal (core/heal.py): find what has quietly gone wrong and fix what is safe to fix.

    venv/bin/python scripts/self_heal.py              # check and fix, print what was done
    venv/bin/python scripts/self_heal.py --notify     # + Telegram for fixes worth telling and new problems
    venv/bin/python scripts/self_heal.py --dry-run    # check only: what would be fixed
    venv/bin/python scripts/self_heal.py --only calendar,liveness

Runs every 10 minutes (ai-coach-heal.timer, with --notify). Run it as coach.
Exit code: 0 = nothing open, 1 = a problem it couldn't fix, 2 = error.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import heal  # noqa: E402
from core.api_log import trigger  # noqa: E402
from logging_config import setup_logging  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Self-heal checks and fixes.")
    parser.add_argument("--notify", action="store_true", help="Telegram for fixes worth telling and new problems")
    parser.add_argument("--dry-run", action="store_true", help="check only, fix nothing")
    parser.add_argument("--only", help="comma-separated checks: " + ",".join(heal.CHECKS))
    args = parser.parse_args()
    setup_logging("heal.log")
    only = tuple(args.only.split(",")) if args.only else heal.CHECKS
    unknown = [c for c in only if c not in heal.CHECKS]
    if unknown:
        print(f"Unknown check(s): {', '.join(unknown)}")
        return 2
    r = heal.run(dry_run=args.dry_run, only=only)
    heal.finish(r, notify=args.notify)
    print(json.dumps(r.summary(), indent=1, ensure_ascii=False))
    return 1 if r.problems else 0


if __name__ == "__main__":
    with trigger("heal"):  # tags this run's calls on the System page
        sys.exit(main())
