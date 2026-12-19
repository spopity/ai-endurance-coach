"""
The systemd watchdog (2026-12-19): the dashboard (app.py) and the Telegram bot tell systemd they are
alive from inside their event loop. A loop that hangs stops the pings, and after WatchdogSec
systemd kills the service and Restart=on-failure starts it again. Restart=on-failure alone only
catches a crash; a hung process looked "active" forever. core/heal.py tells the athlete when it
happened.

sd_notify without a dependency: one datagram to $NOTIFY_SOCKET. Outside systemd (tests, a run by
hand) there is no socket and nothing happens.
"""
import asyncio
import logging
import os
import socket

logger = logging.getLogger("AI_COACH_V1.watchdog")


def notify(message: str) -> bool:
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return False
    if path.startswith("@"):   # abstract socket
        path = "\0" + path[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(path)
            s.sendall(message.encode())
        return True
    except OSError as e:
        logger.warning(f"sd_notify failed: {e}")
        return False


def interval() -> float | None:
    """Seconds between pings (a third of WatchdogSec), or None when no watchdog is set for us."""
    usec = os.environ.get("WATCHDOG_USEC")
    pid = os.environ.get("WATCHDOG_PID")
    if not usec or (pid and pid != str(os.getpid())):
        return None
    try:
        return max(1.0, int(usec) / 1e6 / 3)
    except ValueError:
        return None


def ping() -> bool:
    return notify("WATCHDOG=1")


async def keep_alive():
    """A task in the event loop: pings while the loop runs."""
    every = interval()
    if not every:
        return
    logger.info(f"systemd watchdog: pinging every {every:.0f} s")
    while True:
        ping()
        await asyncio.sleep(every)
