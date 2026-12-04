"""
Body weight: the athlete's last weigh-in is their weight everywhere. (2026-12-04: the Withings
weigh-ins were stored in daily_metrics, but athlete_profile.weight_kg - what W/kg, fuelling grams,
ride-time estimates, the race planner and the late-ride kJ use - came from the Intervals.icu
settings, a value set by hand months earlier and kilos off the last weigh-in. The athlete weighs in now and then,
not daily, so the last measured number holds until the next one.)

- latest(): the last weigh-in in daily_metrics (Withings, ingest/import_withings.py).
- set_profile(): writes it into athlete_profile.weight_kg; import_profile uses it before
  Intervals.icu's own setting, which is only the fallback when there is no weigh-in.
- push(): sends new weigh-ins to Intervals.icu (the wellness day's weight, so its W/kg and charts
  follow) and the latest to Strava (the athlete's weight; needs the profile:write scope - re-run
  ingest/strava_auth.py once). What was sent is kept in state/weight_push.json, so each weigh-in
  goes out once; a failed send is tried again on the next sync.
"""
import json
import logging
import os
from datetime import date, timedelta

import requests

from core.db import ROOT

logger = logging.getLogger("AI_COACH_V1.weight")

STATE_PATH = os.path.join(ROOT, "state", "weight_push.json")
INTERVALS_API = "https://intervals.icu/api/v1"
PUSH_DAYS = 30            # weigh-ins older than this are not sent to Intervals.icu
STRAVA_SCOPE = "profile:write"


def latest(cur) -> tuple[date, float] | None:
    """(day, kg) of the last weigh-in, or None."""
    cur.execute("SELECT day, weight_kg FROM daily_metrics WHERE weight_kg IS NOT NULL ORDER BY day DESC LIMIT 1;")
    row = cur.fetchone()
    if not row:
        return None
    day, kg = (row["day"], row["weight_kg"]) if isinstance(row, dict) else row
    return day, round(float(kg), 2)


def set_profile(cur) -> tuple[date, float] | None:
    """Puts the last weigh-in into athlete_profile; returns it (None: no weigh-in, profile as is)."""
    last = latest(cur)
    if last:
        cur.execute("""
            UPDATE athlete_profile SET weight_kg = %s, updated_at = now()
            WHERE id = 1 AND weight_kg IS DISTINCT FROM %s;
        """, (last[1], last[1]))
    return last


def _load() -> dict:
    try:
        with open(STATE_PATH) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state.setdefault("intervals", {})
    return state


def _save(state: dict):
    tmp = f"{STATE_PATH}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(state, f, indent=1, sort_keys=True)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        logger.warning(f"{STATE_PATH} not written: {e}")


def _push_intervals(env: dict, day: date, kg: float):
    resp = requests.put(f"{INTERVALS_API}/athlete/{env['INTERVALS_ATHLETE_ID']}/wellness/{day.isoformat()}",
                        auth=("API_KEY", env["INTERVALS_API_KEY"]), json={"weight": kg}, timeout=30)
    resp.raise_for_status()


def _push_strava(kg: float):
    from core import strava
    if STRAVA_SCOPE not in strava.granted_scopes():
        raise PermissionError(f"Strava token lacks {STRAVA_SCOPE} - re-run ingest/strava_auth.py")
    strava._request("PUT", "/athlete", strava.access_token(), data={"weight": kg})


def push(weighins: dict[date, float], env: dict, today: date | None = None) -> list[str]:
    """Sends the weigh-ins not sent yet (with this value). Returns one line per send or failure."""
    if not weighins:
        return []
    today = today or date.today()
    state, out = _load(), []
    for day, kg in sorted(weighins.items()):
        key = day.isoformat()
        if day < today - timedelta(days=PUSH_DAYS) or state["intervals"].get(key) == kg:
            continue
        try:
            _push_intervals(env, day, kg)
            state["intervals"][key] = kg
            out.append(f"Intervals.icu: {kg:g} kg on {key}")
        except Exception as e:
            out.append(f"Intervals.icu: {key} not sent ({e})")
    cutoff = (today - timedelta(days=PUSH_DAYS + 7)).isoformat()
    state["intervals"] = {d: kg for d, kg in state["intervals"].items() if d >= cutoff}

    day, kg = max(weighins.items())
    if state.get("strava") != [day.isoformat(), kg]:
        try:
            _push_strava(kg)
            state["strava"] = [day.isoformat(), kg]
            out.append(f"Strava: {kg:g} kg")
        except PermissionError as e:
            if state.get("strava_warned") != day.isoformat():   # once per weigh-in, not every sync
                out.append(f"Strava: not sent ({e})")
                state["strava_warned"] = day.isoformat()
        except Exception as e:
            out.append(f"Strava: not sent ({e})")
    _save(state)
    for line in out:
        logger.info(f"Weight push - {line}")
    return out
