-- A more granular history (2026-12-19, the athlete's review of the coach's "I don't have that"
-- answers). Idempotent: safe to re-run.

-- 1. The planned workout each activity was paired with on Intervals.icu (core/session_analysis.py),
--    so "73% of the plan" can be explained from the planned load, and a test is recognised by its
--    planned name even after Strava renamed the activity ("CS test 3+9 min" -> "Morning Run").
ALTER TABLE activities ADD COLUMN IF NOT EXISTS planned_event_id BIGINT;
ALTER TABLE activities ADD COLUMN IF NOT EXISTS planned_name TEXT;
ALTER TABLE activities ADD COLUMN IF NOT EXISTS planned_load DOUBLE PRECISION;
ALTER TABLE activities ADD COLUMN IF NOT EXISTS planned_moving_time_sec INTEGER;
ALTER TABLE activities ADD COLUMN IF NOT EXISTS planned_steps JSONB;      -- the workout's steps, repeats expanded
ALTER TABLE activities ADD COLUMN IF NOT EXISTS compliance_pct DOUBLE PRECISION;

UPDATE activities SET compliance_pct = (raw_payload->>'compliance')::float,
                      planned_event_id = (raw_payload->>'paired_event_id')::bigint
WHERE compliance_pct IS NULL AND raw_payload->>'compliance' IS NOT NULL;

-- 2. The real intervals of a session: the planned steps laid over the effort (speed / power / heart
--    rate, second by second) - not the watch's laps, which mix auto 1 km splits with the workout.
CREATE TABLE IF NOT EXISTS activity_intervals (
    external_id      TEXT NOT NULL,
    idx              INTEGER NOT NULL,          -- order in the session
    kind             TEXT NOT NULL,             -- warmup | work | recovery | steady | cooldown
    label            TEXT,                      -- the planned step's text ("All-out 9 min, even pace")
    planned_sec      INTEGER,                   -- the planned step's duration
    target           TEXT,                      -- the planned target ("Z5 HR", "95-105% FTP")
    start_sec        INTEGER NOT NULL,          -- elapsed seconds from the start of the recording
    end_sec          INTEGER NOT NULL,
    duration_sec     INTEGER NOT NULL,
    distance_m       DOUBLE PRECISION,
    speed_mps        DOUBLE PRECISION,
    pace_sec_per_km  DOUBLE PRECISION,          -- runs: true seconds per km
    avg_hr           DOUBLE PRECISION,
    max_hr           DOUBLE PRECISION,
    avg_power_w      DOUBLE PRECISION,
    np_w             DOUBLE PRECISION,
    avg_cadence      DOUBLE PRECISION,
    PRIMARY KEY (external_id, idx)
);

-- 3. Per session: how the intervals were found, and what happens inside the session (durability).
CREATE TABLE IF NOT EXISTS activity_analysis (
    external_id          TEXT PRIMARY KEY,
    analyzed_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    method               TEXT,      -- plan+ai | plan+code | efforts | none
    plan_source          TEXT,      -- intervals_event | none
    work_found           INTEGER,
    work_planned         INTEGER,
    score                DOUBLE PRECISION,  -- how clearly the work steps stand out (0-1)
    note                 TEXT,
    kj_total             DOUBLE PRECISION,
    kj_before_work       DOUBLE PRECISION,  -- rides: work done before the first work interval
    steady_decoupling_pct DOUBLE PRECISION, -- output:HR drift over the longest steady stretch only
    work_hr_drift_bpm    DOUBLE PRECISION,  -- last vs first rep of the same length
    work_fade_pct        DOUBLE PRECISION,  -- last vs first rep output, %
    metrics              JSONB
);

-- 4. Fitness tests: every result kept, with its inputs and why it was rejected.
CREATE TABLE IF NOT EXISTS fitness_tests (
    external_id  TEXT NOT NULL,
    kind         TEXT NOT NULL,          -- cs | ramp | ftp20 | durability
    day          DATE NOT NULL,
    valid        BOOLEAN NOT NULL,
    result       JSONB NOT NULL,         -- cs/d_prime/pace, ftp, best_1min, ... (partial results too)
    inputs       JSONB NOT NULL,
    reason       TEXT,                   -- why it isn't usable, in words
    told_at      TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (external_id, kind)
);

-- 5. Every chat turn, both channels, kept: the coach's memory past the last 6 messages.
CREATE TABLE IF NOT EXISTS chat_log (
    id        BIGSERIAL PRIMARY KEY,
    at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    channel   TEXT NOT NULL,            -- telegram | dashboard
    agent     TEXT,
    model     TEXT,
    question  TEXT NOT NULL,
    answer    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_log_at ON chat_log (at);

-- 6. pace_sec_per_km held Intervals.icu's "pace", which is a speed in m/s (2.75 for a 6:03/km
--    marathon). Stored as true seconds per km from now on (ingest/field_map.py); old rows converted
--    once (a value under 30 can only be m/s).
UPDATE activities SET pace_sec_per_km = 1000.0 / pace_sec_per_km
WHERE pace_sec_per_km > 0 AND pace_sec_per_km < 30;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'coach_reader') THEN
        GRANT SELECT ON activity_intervals, activity_analysis, fitness_tests, chat_log TO coach_reader;
    END IF;
END $$;
