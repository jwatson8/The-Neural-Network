-- Per-movie rating counts by gender, the input to the women's popularity boost.
-- Read-only. Output: offline_boost/women_lift_counts.csv (movie IDs and counts only).
-- Run with:  psql -X -q -f 2_export_boost_counts.sql > women_lift_counts.csv
--
-- Live ratings from 2026-11-17 to 2026-12-08 (UTC), users with a known gender.
-- f_rated / m_rated: women / men who rated the movie; f_good / m_good: of those, rated 7-10.
-- Movies with fewer than 20 such ratings are left out.
SET statement_timeout = '15min';
\copy (SELECT h.movie_id, count(*) FILTER (WHERE u.gender = 'F') AS f_rated, count(*) FILTER (WHERE u.gender = 'F' AND h.latest_rating >= 7) AS f_good, count(*) FILTER (WHERE u.gender = 'M') AS m_rated, count(*) FILTER (WHERE u.gender = 'M' AND h.latest_rating >= 7) AS m_good FROM user_movie_history h JOIN users u USING (user_id) WHERE h.latest_rating IS NOT NULL AND u.gender IN ('F', 'M') AND h.last_recorded_rating_at >= '2026-11-17' AND h.last_recorded_rating_at < '2026-12-09' GROUP BY h.movie_id HAVING count(*) >= 20 ORDER BY h.movie_id) TO STDOUT WITH CSV HEADER
