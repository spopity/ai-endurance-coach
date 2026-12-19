"""
Hourly health check of everything that can fail quietly; Telegram only when something goes
wrong or recovers (state in state/health_alerts.json), never repeated while it stays wrong.

Checks:
- every external service in api_calls (Gemini, Claude, Garmin, Intervals.icu, Strava, Ollama...):
  the last 3 hours have >= 3 failures making up half or more of the calls,
- money / auth errors on any call in the last 3 hours (402, 401, 403, exhausted credits, revoked
  tokens) - one is enough, since the fallbacks hide them (e.g. Gemini credits ran out in Nov 2026
  and 67 coach answers quietly came from the fallback),
- the newest backup in /var/backups/ai-coach is older than 30 h, or its copy on the NAS is,
- no Garmin health day (HRV) for the last 2 days,
- an ai-coach systemd unit in the failed state,
- the devices (core/devices.py): the watch stopped recording something it normally does (heart
  rate, HRV, sleep, steps), an activity without heart rate or power, no weigh-in for 2 weeks -
  sent as its own message asking the athlete to check the device; "back" when it records again
  (not for a single activity: that one can't come back).

The Intervals.icu API itself has its own 15-minute check (check_intervals_api.py).

Run:
    python scripts/check_health.py [--notify]
"""
import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.db import load_env  # noqa: E402
from core.notify import notify_telegram  # noqa: E402
from core.overview import query  # noqa: E402
from logging_config import setup_logging  # noqa: E402

logger = logging.getLogger("AI_COACH_V1.health")

STATE_PATH = os.path.join(ROOT, "state", "health_alerts.json")
BACKUP_DIR = "/var/backups/ai-coach"
WINDOW = "3 hours"
MIN_ERRORS = 3
BACKUP_MAX_AGE_H = 30
GARMIN_MAX_AGE_DAYS = 2
MONEY_AUTH = re.compile(r"\b(401|402|403)\b|RESOURCE_EXHAUSTED.*(credit|billing|prepay)|credits? (are )?(depleted|exhausted)"
                        r"|invalid_grant|unauthori[sz]ed|token (has )?expired|quota exceeded", re.IGNORECASE)


def check_services() -> dict:
    out = {}
    rows = query(f"""SELECT service, count(*) n, count(*) FILTER (WHERE NOT ok) bad,
                            (array_agg(left(error, 160) ORDER BY ts DESC) FILTER (WHERE NOT ok))[1] last_error
                     FROM api_calls WHERE ts > now() - interval '{WINDOW}' GROUP BY service;""", ())
    for r in rows:
        if r["bad"] >= MIN_ERRORS and r["bad"] * 2 >= r["n"]:
            out[f"errors:{r['service']}"] = (f"{r['service']}: {r['bad']} of {r['n']} calls failed in the last "
                                            f"{WINDOW} - last error: {r['last_error']}")
    rows = query(f"""SELECT service, component, left(error, 200) error FROM api_calls
                     WHERE ts > now() - interval '{WINDOW}' AND NOT ok AND error IS NOT NULL ORDER BY ts DESC;""", ())
    for r in rows:
        if MONEY_AUTH.search(r["error"] or "") and f"auth:{r['service']}" not in out:
            out[f"auth:{r['service']}"] = (f"{r['service']} ({r['component']}): credits, billing or login problem - "
                                          f"{r['error']}")
    return out


def still_failing(key: str) -> bool:
    """An API problem (errors:/auth:) is resolved only by a successful call after its last failure - failures
    ageing out of WINDOW with no call since (Gemini credits ran out, 19.12.2026) aren't a fix."""
    if not key.startswith(("errors:", "auth:")):
        return False
    service = key.split(":", 1)[1]
    rows = query("""SELECT EXISTS (SELECT 1 FROM api_calls WHERE service = %s AND ok
                                   AND ts > (SELECT coalesce(max(ts), '-infinity') FROM api_calls
                                             WHERE service = %s AND NOT ok)) recovered;""", (service, service))
    return not rows[0]["recovered"]


def check_backup() -> dict:
    try:
        files = [os.path.join(BACKUP_DIR, n) for n in os.listdir(BACKUP_DIR) if n.startswith("db-") and n.endswith(".enc")]
    except OSError as e:
        return {"backup": f"backup folder unreadable: {e}"}
    if not files:
        return {"backup": "no backup found in " + BACKUP_DIR}
    age_h = (time.time() - max(os.path.getmtime(f) for f in files)) / 3600
    return {"backup": f"the newest backup is {age_h:.0f} h old"} if age_h > BACKUP_MAX_AGE_H else {}


def check_nas_copy() -> dict:
    """The off-machine copy (scripts/backup.py): only checked once NAS_PASSWORD is set."""
    if not load_env().get("NAS_PASSWORD"):
        return {}
    try:
        with open(os.path.join(ROOT, "state", "backup_nas.json")) as f:
            last = json.load(f)["last_ok"]
    except (OSError, ValueError, KeyError):
        return {"nas": "the backup has never been copied to the NAS"}
    from datetime import datetime
    age_h = (datetime.now() - datetime.fromisoformat(last)).total_seconds() / 3600
    return {"nas": f"the last backup copy on the NAS is {age_h:.0f} h old"} if age_h > BACKUP_MAX_AGE_H else {}


def check_garmin() -> dict:
    rows = query("SELECT max(day) last FROM daily_metrics WHERE hrv IS NOT NULL;", ())
    last = rows[0]["last"] if rows else None
    from datetime import date
    if not last or (date.today() - last).days > GARMIN_MAX_AGE_DAYS:
        return {"garmin": f"no Garmin health data (HRV) since {last} - readiness runs without it"}
    return {}


def check_units() -> dict:
    try:
        res = subprocess.run(["systemctl", "list-units", "--failed", "--no-legend", "--plain", "ai-coach*"],
                             capture_output=True, text=True, timeout=20)
    except Exception as e:
        return {"systemd": f"couldn't read systemd: {e}"}
    failed = [line.split()[0] for line in res.stdout.splitlines() if line.strip()]
    return {f"unit:{u}": f"{u} failed - journalctl -u {u}" for u in failed}


def check_devices() -> dict:
    from core.devices import check
    return check()


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", action="store_true")
    args = ap.parse_args()
    setup_logging("health.log")
    env = load_env()

    problems = {}
    for check in (check_services, check_backup, check_nas_copy, check_garmin, check_units, check_devices):
        try:
            problems.update(check())
        except Exception as e:
            logger.error(f"{check.__name__} failed: {e}", exc_info=True)
            problems[f"check:{check.__name__}"] = f"health check {check.__name__} itself failed: {e}"

    before = load_state()
    for k in before:
        if k not in problems and still_failing(k):
            problems[k] = before[k]
    new = {k: v for k, v in problems.items() if k not in before}
    fixed = [k for k in before if k not in problems]
    for k, v in problems.items():
        logger.warning(f"Problem: {v}")
    device = lambda k: k.startswith(("watch:", "act:", "scale"))  # noqa: E731
    new_sys = {k: v for k, v in new.items() if not device(k)}
    new_dev = {k: v for k, v in new.items() if device(k)}
    if args.notify and new_sys:
        notify_telegram(env, "⚠️ AI coach health check:\n" + "\n".join(f"- {v}" for v in new_sys.values()))
    if args.notify and new_dev:
        notify_telegram(env, "Please check your devices:\n" + "\n".join(new_dev.values()))
    fixed_sys = [k for k in fixed if not device(k)]
    fixed_dev = [k for k in fixed if k.startswith(("watch:", "scale"))]   # a single activity can't come back
    if args.notify and fixed_sys:
        notify_telegram(env, "✅ Resolved:\n" + "\n".join(f"- {before[k]}" for k in fixed_sys))
    if args.notify and fixed_dev:
        names = {"watch:heart": "heart rate", "watch:hrv": "overnight HRV", "watch:sleep": "sleep",
                 "watch:steps": "steps", "scale": "weigh-ins"}
        notify_telegram(env, "✅ Recording again: " + ", ".join(names.get(k, k) for k in fixed_dev) + " - thanks!")
    if not problems:
        logger.info("All checks OK.")
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(problems, f, indent=1)
    os.replace(tmp, STATE_PATH)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
