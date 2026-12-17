-- The "Last workout" note on the dashboard (core/workout_review.py): the head coach's private
-- review of how a workout was executed against its plan and how it fits the training.
-- level: good / note / watch. Idempotent: safe to re-run.
ALTER TABLE activities ADD COLUMN IF NOT EXISTS review text;
ALTER TABLE activities ADD COLUMN IF NOT EXISTS review_level text;
ALTER TABLE activities ADD COLUMN IF NOT EXISTS review_at timestamptz;
