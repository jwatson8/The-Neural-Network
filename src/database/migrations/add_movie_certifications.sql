-- Add nullable metadata only; existing catalog rows and movie IDs are preserved.
SET LOCAL lock_timeout = '5s';
-- next
SET LOCAL statement_timeout = '120s';
-- next
SELECT pg_advisory_xact_lock(739103005);
-- next
ALTER TABLE movies
    ADD COLUMN IF NOT EXISTS us_certification VARCHAR(10),
    ADD COLUMN IF NOT EXISTS certification_source VARCHAR(32),
    ADD COLUMN IF NOT EXISTS certification_checked_at TIMESTAMPTZ;
-- next
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'movies'::regclass AND conname = 'ck_movie_us_certification') THEN
        ALTER TABLE movies ADD CONSTRAINT ck_movie_us_certification
            CHECK (us_certification IS NULL OR us_certification IN ('G','PG','PG-13','R','NC-17'));
    END IF;
END $$;
