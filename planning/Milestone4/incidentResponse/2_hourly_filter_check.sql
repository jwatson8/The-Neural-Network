-- Hourly check that the age filter (PR #86, merged 2026-12-03 05:09 UTC) took effect.
-- If the filter works, serves_to_under_13 stays at normal levels while with_disallowed drops to 0.
-- Read-only: a single SELECT. Output in results/2_hourly_filter_check_2026-12-04.txt.
-- Change the served_at lower bound to look at a different window.
SET TIME ZONE 'UTC';
SELECT date_trunc('hour', s.served_at) AS hour,
       count(*) AS serves_to_under_13,
       count(*) FILTER (WHERE EXISTS (
         SELECT 1 FROM jsonb_array_elements(s.recommendations) i
         LEFT JOIN movies m ON m.movie_id = i->>'movie_id'
         WHERE m.us_certification IS NULL OR m.us_certification NOT IN ('G','PG'))) AS with_disallowed,
       max(s.served_at) FILTER (WHERE true) AS last_serve
FROM recommendation_serves s JOIN users u USING (user_id)
WHERE u.age < 13 AND s.served_at >= '2026-12-02 18:00+00'
GROUP BY 1 ORDER BY 1;
