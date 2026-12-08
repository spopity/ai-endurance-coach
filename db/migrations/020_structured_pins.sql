-- Structured pinned sessions (2026-12-08): the coach's proposal says what each part of the day
-- is (main session and an optional add-on, e.g. "ftp_test" + "gym_upper"), so the plan reads the
-- kinds instead of guessing them from the text (core/schedule.pin_parts). NULL: an older proposal,
-- read from its text when applied.
-- Idempotent: safe to re-run.
ALTER TABLE next_session_proposals ADD COLUMN IF NOT EXISTS parts JSONB;
