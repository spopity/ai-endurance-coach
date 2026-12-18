"""
Fills activity_bests (core/bests.py) with the best efforts of the whole history: peak power of every
ride and the fastest 5k / 10k / half / marathon of every run, from Intervals.icu, a year at a time.
After that, every sync keeps the last days up to date. Safe to re-run.

Run as coach:
    sudo -u coach venv/bin/python scripts/backfill_bests.py              # from the first activity
    sudo -u coach venv/bin/python scripts/backfill_bests.py --since 2024-01-01
"""
import argparse
import logging
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import bests  # noqa: E402
from core.api_log import trigger  # noqa: E402
from core.overview import query  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill personal-record best efforts from Intervals.icu.")
    parser.add_argument("--since", type=date.fromisoformat, help="first day (default: the first activity)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    since = args.since or query("SELECT min(start_time)::date AS d FROM activities;")[0]["d"]
    if not since:
        print("No activities.")
        return 0
    with trigger("backfill_bests"):
        n = bests.backfill(since)
    print(f"Stored {n} best-effort values since {since}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
