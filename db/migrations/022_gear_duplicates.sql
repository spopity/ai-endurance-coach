-- The same ride uploaded to Strava twice (an indoor app and the Edge, 2026-12-08, core/gear.py):
-- the copy is flagged and its km don't count for the chain or tyres.
-- Idempotent: safe to re-run.
ALTER TABLE gear_activities ADD COLUMN IF NOT EXISTS elapsed_s INT;
ALTER TABLE gear_activities ADD COLUMN IF NOT EXISTS duplicate BOOLEAN NOT NULL DEFAULT false;
