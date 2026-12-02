-- The single morning decision (2026-12-02, core/today.py):
-- 1. The morning check-in gets "very tired" (after a rough night): a recovery signal of its own.
-- 2. A change agreed in chat is a pending proposal for a DAY: Apply pins it to that day
--    (core/availability.py), so the plan, the workouts and every channel follow it. A swap is
--    two proposals of one chat turn, applied together.
-- Idempotent: safe to re-run.
ALTER TABLE daily_checkin DROP CONSTRAINT IF EXISTS daily_checkin_body_check;
ALTER TABLE daily_checkin ADD CONSTRAINT daily_checkin_body_check
    CHECK (body IN ('fresh', 'normal', 'sore', 'very_sore', 'tired', 'off', 'ill'));

ALTER TABLE next_session_proposals ADD COLUMN IF NOT EXISTS day DATE;   -- NULL: the next training day
ALTER TABLE next_session_proposals ADD COLUMN IF NOT EXISTS note TEXT;  -- e.g. "moved from Monday"
