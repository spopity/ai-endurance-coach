"""
The KOM agent's switch (2026-12-13, the athlete's request: on and off from Telegram; 2026-12-19:
start | pause | stop).

- start: everything on - sync every 3 h, KOM gained/lost and weather-window alerts, segment answers.
- pause: it keeps syncing and answering segment questions, but sends no alerts. KOMs gained or lost
  meanwhile arrive as one message after /kom start; weather windows found meanwhile are dropped
  (they would be old news). The KOM side reads the mode (/opt/kom scripts/sync.py).
- stop: everything off - no sync, no alerts, no answers.
Stop survives a reboot, and so does pause.

The bot runs as the unprivileged `coach` user and can't start or stop services. So /kom writes
state/kom_switch.json ({"on": true|false, "mode", "at", "by"}; "on" is false only for stop). A
root-owned systemd path unit (deploy/ai-coach-kom-switch.path) watches the file and runs
scripts/kom_switch.py, which enables or disables exactly two units from "on": kom-api.service (the
chat) and kom-sync.timer (sync and alerts).
"""
import json
import os
import subprocess
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWITCH = os.path.join(ROOT, "state", "kom_switch.json")
UNITS = ("kom-api.service", "kom-sync.timer")


def wanted() -> bool | None:
    """The switch's position, or None when it was never set."""
    try:
        with open(SWITCH) as f:
            value = json.load(f).get("on")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, bool) else None


MODES = ("start", "pause", "stop")
ALIASES = {"on": "start", "off": "stop", "resume": "start"}


def mode() -> str | None:
    """start | pause | stop, or None when the switch was never set. A file from before the modes
    has only "on": true = start, false = stop."""
    try:
        with open(SWITCH) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("mode") in MODES:
        return data["mode"]
    on = data.get("on")
    return ("start" if on else "stop") if isinstance(on, bool) else None


def set_mode(new: str, by: str = "telegram"):
    new = ALIASES.get(new, new)
    if new not in MODES:
        raise ValueError(f"Unknown KOM mode {new!r}")
    tmp = SWITCH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"on": new != "stop", "mode": new,
                   "at": datetime.now().astimezone().isoformat(timespec="seconds"), "by": by}, f)
    os.replace(tmp, SWITCH)


def set_switch(on: bool, by: str = "telegram"):
    set_mode("start" if on else "stop", by)


def running() -> dict[str, bool]:
    """Each unit: active right now (systemctl is-active works without privileges)."""
    out = {}
    for unit in UNITS:
        r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10)
        out[unit] = r.stdout.strip() == "active"
    return out


def wait_for(on: bool, timeout: float = 20, poll: float = 1, probe=running) -> bool:
    """True once every unit is in the wanted state (the path unit acts within a second or two)."""
    end = time.monotonic() + timeout
    while True:
        if all(v == on for v in probe().values()):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(poll)


def status_text() -> str:
    state = running()
    if all(state.values()):
        head = ("⏸ The KOM agent is PAUSED: it syncs and answers segment questions, but sends no alerts."
                if mode() == "pause" else
                "🟢 The KOM agent is ON: segment questions, sync every 3 h and KOM / weather-window alerts.")
    elif not any(state.values()):
        head = "⏹ The KOM agent is STOPPED: no sync, no alerts, and it doesn't answer segment questions."
    else:
        head = "⚠️ The KOM agent is half on: " + ", ".join(f"{u} {'on' if v else 'off'}" for u, v in state.items())
    return head + "\n/kom start · /kom pause · /kom stop"


def current() -> str:
    """The mode as it runs: the switch's mode when the units follow it, "stop" when they're off."""
    state = running()
    if not any(state.values()):
        return "stop"
    return "pause" if mode() == "pause" else "start"
