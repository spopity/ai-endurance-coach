"""
Finds the real intervals of past rides and runs (core/session_analysis.py): the planned workout laid
over the effort where there was one (from Nov 2026, with Gemini), the clear efforts otherwise. New
sessions are analysed after every sync; an activity the backfill skipped is analysed when the coach
asks for its details. Fitness tests found here are stored, never sent (older than 3 days). Safe to re-run:
only sessions without an analysis are done, unless --redo.

Run as coach:
    sudo -u coach venv/bin/python scripts/backfill_sessions.py                 # since 2022
    sudo -u coach venv/bin/python scripts/backfill_sessions.py --since 2026-11-01 --redo
"""
import argparse
import logging
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import session_analysis  # noqa: E402
from core.api_log import trigger  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill the real intervals of past sessions.")
    parser.add_argument("--since", type=date.fromisoformat, default=date(2022, 1, 1))
    parser.add_argument("--limit", type=int, help="at most this many sessions")
    parser.add_argument("--no-ai", action="store_true", help="the code matcher only (no Gemini calls)")
    parser.add_argument("--redo", action="store_true", help="analyse again sessions already analysed")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    with trigger("backfill_sessions"):
        n = session_analysis.backfill(args.since, use_ai=not args.no_ai, limit=args.limit, redo=args.redo)
    print(f"Analysed {n} sessions since {args.since}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
