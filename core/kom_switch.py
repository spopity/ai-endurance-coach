"""
The KOM agent's on/off switch (2026-12-13, the athlete's request: on and off from Telegram).

The bot runs as the unprivileged `coach` user and can't start or stop services. So /kom on|off
writes state/kom_switch.json ({"on": true|false, "at", "by"}). A root-owned systemd path unit
(deploy/ai-coach-kom-switch.path) watches the file and runs scripts/kom_switch.py, which enables or
disables exactly two units: kom-api.service (the chat) and kom-sync.timer (sync and alerts). Off
survives a reboot.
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


def set_switch(on: bool, by: str = "telegram"):
    tmp = SWITCH + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"on": bool(on), "at": datetime.now().astimezone().isoformat(timespec="seconds"), "by": by}, f)
    os.replace(tmp, SWITCH)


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
        head = "🟢 The KOM agent is ON: segment questions, sync every 3 h and KOM / weather-window alerts."
    elif not any(state.values()):
        head = "⏸ The KOM agent is OFF: no sync, no alerts, and it doesn't answer segment questions."
    else:
        head = "⚠️ The KOM agent is half on: " + ", ".join(f"{u} {'on' if v else 'off'}" for u, v in state.items())
    return head + "\n/kom on · /kom off"
