-- Under-13 restricted-movie exposure audit (Milestone 4 incident response).
-- First run on the VM 2026-12-04 ~00:20 UTC; output in results/1_minor_exposure_audit_2026-12-04.txt.
--
-- Read-only against real tables: every statement on users, movies, recommendation_serves
-- and user_movie_history is a SELECT. The three TEMP tables are private to this session
-- and are dropped when psql exits. Not wrapped in BEGIN READ ONLY because Postgres
-- does not allow CREATE TEMP TABLE inside a read-only transaction.
--
-- "Allowed" for under-13 = G or PG, the same rule as src/service/age_policy.py;
-- unrated movies count as disallowed. To audit 13-17, change `age < 13` to
-- `age >= 13 AND age < 18` and add 'PG-13' to the allowed list.

SET statement_timeout = '15min';
SET TIME ZONE 'UTC';

CREATE TEMP TABLE minors AS SELECT user_id, age FROM users WHERE age < 13;
CREATE UNIQUE INDEX ON minors (user_id);
ANALYZE minors;

-- One row per movie served to an under-13 user, with the movie's current rating.
CREATE TEMP TABLE minor_served AS
SELECT s.request_id, s.user_id, s.served_at, s.model_route, s.model_version,
       item->>'movie_id' AS movie_id,
       CASE WHEN m.movie_id IS NULL THEN 'not in catalog'
            WHEN m.us_certification IS NOT NULL THEN m.us_certification
            WHEN m.certification_checked_at IS NOT NULL THEN 'unrated (checked)'
            ELSE 'unrated (never checked)' END AS rating,
       coalesce(m.us_certification IN ('G','PG'), false) AS allowed
FROM recommendation_serves s
JOIN minors u USING (user_id)
CROSS JOIN LATERAL jsonb_array_elements(s.recommendations) AS item
LEFT JOIN movies m ON m.movie_id = item->>'movie_id';
ANALYZE minor_served;

\echo '\n== 1. All users by age bracket (unknown age = no API age, incl. junk IDs)'
SELECT CASE WHEN age IS NULL THEN 'unknown' WHEN age < 13 THEN 'under_13'
            WHEN age < 18 THEN '13_17' ELSE 'adult' END AS bracket,
       count(*) AS users
FROM users GROUP BY 1 ORDER BY 1;

\echo '\n== 2. Under-13 headline numbers (allowed = G or PG, the current serving policy)'
SELECT (SELECT count(*) FROM minors) AS under_13_users,
       (SELECT count(DISTINCT h.user_id) FROM user_movie_history h JOIN minors USING (user_id)
         WHERE h.last_recorded_watch_at IS NOT NULL) AS users_who_watched_anything,
       (SELECT count(DISTINCT user_id) FROM minor_served) AS users_served,
       (SELECT count(DISTINCT request_id) FROM minor_served) AS serves,
       (SELECT count(DISTINCT user_id) FROM minor_served WHERE NOT allowed) AS users_served_disallowed,
       (SELECT count(DISTINCT request_id) FROM minor_served WHERE NOT allowed) AS serves_with_disallowed;

\echo '\n== 3. What we served under-13 users, by rating'
SELECT rating, allowed, count(*) AS items_served, count(DISTINCT request_id) AS serves,
       count(DISTINCT user_id) AS users, count(DISTINCT movie_id) AS movies
FROM minor_served GROUP BY 1, 2 ORDER BY allowed, items_served DESC;

\echo '\n== 4. Serves with a disallowed movie, by day and route (age filter merged 2026-12-03 05:09 UTC)'
SELECT served_at::date AS day, model_route,
       count(DISTINCT request_id) AS serves_with_disallowed,
       count(DISTINCT request_id) FILTER (WHERE rating IN ('R','NC-17')) AS serves_with_r_or_nc17,
       count(DISTINCT user_id) AS users
FROM minor_served WHERE NOT allowed
GROUP BY 1, 2 ORDER BY 1, 2;

\echo '\n== 5. What under-13 users watched at all (any source), by rating'
SELECT CASE WHEN m.us_certification IS NOT NULL THEN m.us_certification
            WHEN m.certification_checked_at IS NOT NULL THEN 'unrated (checked)'
            ELSE 'unrated (never checked)' END AS rating,
       count(*) AS user_movie_pairs, count(DISTINCT h.user_id) AS users,
       count(DISTINCT h.movie_id) AS movies
FROM user_movie_history h
JOIN minors USING (user_id)
JOIN movies m USING (movie_id)
WHERE h.last_recorded_watch_at IS NOT NULL
GROUP BY 1 ORDER BY 2 DESC;

-- Served-then-watched: history keeps only the LAST watch time, so "after" means the
-- most recent watch came after the first time we served that movie to that user.
CREATE TEMP TABLE served_watched AS
SELECT ms.user_id, ms.movie_id, ms.rating, ms.allowed,
       min(ms.served_at) AS first_served_at, count(DISTINCT ms.request_id) AS times_served,
       (array_agg(ms.model_route ORDER BY ms.served_at))[1] AS first_route,
       h.last_recorded_watch_at,
       h.last_recorded_watch_at >= min(ms.served_at) AS watched_after_serve
FROM minor_served ms
JOIN user_movie_history h ON h.user_id = ms.user_id AND h.movie_id = ms.movie_id
WHERE h.last_recorded_watch_at IS NOT NULL
GROUP BY ms.user_id, ms.movie_id, ms.rating, ms.allowed, h.last_recorded_watch_at;

\echo '\n== 6. Served movies the under-13 user also watched, by rating'
SELECT rating, allowed, count(*) AS user_movie_pairs,
       count(*) FILTER (WHERE watched_after_serve) AS watched_after_serve,
       count(DISTINCT user_id) AS users,
       count(DISTINCT user_id) FILTER (WHERE watched_after_serve) AS users_watched_after_serve
FROM served_watched GROUP BY 1, 2 ORDER BY allowed, user_movie_pairs DESC;

\echo '\n== 7. Sample: disallowed movies served, then watched (R/NC-17 first, latest first)'
SELECT sw.user_id, u.age, sw.movie_id, m.title, sw.rating, sw.first_route,
       sw.times_served, sw.first_served_at, sw.last_recorded_watch_at
FROM served_watched sw
JOIN minors u USING (user_id)
LEFT JOIN movies m USING (movie_id)
WHERE NOT sw.allowed AND sw.watched_after_serve
ORDER BY sw.rating IN ('R','NC-17') DESC, sw.first_served_at DESC
LIMIT 25;
