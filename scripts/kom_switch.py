#!/usr/bin/python3 -I
"""Root side of the KOM switch (core/kom_switch.py): run by deploy/ai-coach-kom-switch.path whenever
state/kom_switch.json changes. Enables or disables exactly kom-api.service and kom-sync.timer -
nothing in the file is passed to a command but the true/false choice."""
import json
import os
import subprocess
import sys

SWITCH = "/opt/ai-coach-v1/state/kom_switch.json"
UNITS = ("kom-api.service", "kom-sync.timer")


def read_switch(path: str = SWITCH) -> bool | None:
    if os.path.islink(path):
        print("refused: the switch file is a symlink", file=sys.stderr)
        return None
    try:
        with open(path) as f:
            value = json.load(f).get("on")
    except (OSError, ValueError, AttributeError) as e:
        print(f"unreadable switch file: {type(e).__name__}", file=sys.stderr)
        return None
    return value if isinstance(value, bool) else None


def commands(on: bool) -> list[list[str]]:
    return [["systemctl", "enable" if on else "disable", "--now", *UNITS]]


def main() -> int:
    on = read_switch()
    if on is None:
        return 1
    for cmd in commands(on):
        subprocess.run(cmd, check=True)
    print(f"KOM agent switched {'on' if on else 'off'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
