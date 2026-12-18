-- Personal records (core/bests.py): each activity's best efforts from Intervals.icu - peak power
-- for set durations (sport 'ride': key = seconds, value = watts) and the fastest time over set
-- distances (sport 'run': key = metres, value = seconds). Refreshed for recent activities after
-- every sync; backfilled once with scripts/backfill_bests.py. Idempotent: safe to re-run.
CREATE TABLE IF NOT EXISTS activity_bests (
    external_id  TEXT NOT NULL,              -- activities.external_id (Intervals.icu id)
    sport        TEXT NOT NULL CHECK (sport IN ('ride', 'run')),
    key          DOUBLE PRECISION NOT NULL,  -- seconds (ride) or metres (run)
    value        DOUBLE PRECISION NOT NULL,  -- watts (ride) or seconds (run)
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (external_id, sport, key)
);
CREATE INDEX IF NOT EXISTS idx_activity_bests_sport_key ON activity_bests (sport, key);

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coach_reader') THEN
        GRANT SELECT ON activity_bests TO coach_reader;
    END IF;
END $$;
