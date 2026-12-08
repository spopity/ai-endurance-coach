-- Gear (2026-12-08, core/gear.py): Strava is the source of truth for which gear an activity used
-- (the athlete sets it there) and for each item's total distance.
-- gear: one row per bike / shoe, refreshed from Strava's /gear/{id}.
-- gear_activities: one row per Strava activity with its gear, Strava's distance and indoor flag -
--   the distance since a service is summed from it (chain: every ride; tyres: outdoor rides only).
-- gear_service: a chain or tyres change (or a chain check) the athlete recorded; it restarts that part's count.
-- Idempotent: safe to re-run.
CREATE TABLE IF NOT EXISTS gear (
    id          TEXT PRIMARY KEY,           -- Strava gear id: b... bike, g... shoe
    kind        TEXT NOT NULL CHECK (kind IN ('bike', 'shoe')),
    name        TEXT NOT NULL,
    brand       TEXT,
    model       TEXT,
    frame_type  INT,                        -- Strava: 1 MTB, 2 cross, 3 road, 4 TT, 5 gravel
    distance_m  DOUBLE PRECISION,           -- Strava's total for the item
    retired     BOOLEAN NOT NULL DEFAULT false,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gear_activities (
    strava_id   BIGINT PRIMARY KEY,
    gear_id     TEXT,                       -- NULL: no gear on Strava
    start_time  TIMESTAMPTZ NOT NULL,
    sport_type  TEXT,
    trainer     BOOLEAN NOT NULL DEFAULT false,
    distance_m  DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS gear_activities_gear ON gear_activities (gear_id, start_time);

CREATE TABLE IF NOT EXISTS gear_service (
    id          SERIAL PRIMARY KEY,
    gear_id     TEXT NOT NULL,
    part        TEXT NOT NULL CHECK (part IN ('chain', 'tyres')),
    day         DATE NOT NULL,
    note        TEXT,                       -- e.g. "replaced", "checked - 0.5% wear"
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
