-- Gender fairness of recommendation quality, per model.
-- Read-only against real tables; temp objects vanish when psql exits.
-- Run with:  psql -v mod=100 -f 1_gender_audit.sql   (1% sample)   or  -v mod=1  (all users)
--
-- Unit: one serve = one top-20 list, served 2026-11-20 .. 2026-12-01 (UTC), so every
-- serve has a complete 7-day window of ratings already ingested.
-- Hit:  a recommended movie rated 7-10 within 7 days after the serve.
-- Bad:  a recommended movie rated 1-6 within 7 days after the serve.
-- Relevant (recall denominator): every movie the user rated 7-10 in that window.
-- Movies already in the user's history were excluded from the list, so any rating
-- of a recommended movie happened after the serve.
-- Averaging: per (user, model) first, then across users, so heavy users don't dominate.
\set ON_ERROR_STOP on
\pset pager off
SET TIME ZONE 'UTC';
SET statement_timeout = '120min';

\echo 'Scoring serves (sample: 1 in' :mod 'users)...'
CREATE TEMP TABLE per_user AS
SELECT s.user_id,
       s.model_route,
       count(*) AS serves,
       avg(m.hits / 20.0) AS precision_at_20,
       avg(m.hits::numeric / m.relevant) FILTER (WHERE m.relevant > 0) AS recall_at_20,
       avg(m.bad / 20.0) AS bad_at_20,
       avg(m.watched / 20.0) AS watched_at_20,
       sum(m.hits) AS hits,
       sum(m.bad) AS bad,
       sum(m.relevant) AS relevant
FROM recommendation_serves s
CROSS JOIN LATERAL (
    SELECT count(*) FILTER (WHERE f.rated AND h.latest_rating >= 7 AND f.rec) AS hits,
           count(*) FILTER (WHERE f.rated AND h.latest_rating < 7 AND f.rec) AS bad,
           count(*) FILTER (WHERE f.watched AND f.rec) AS watched,
           count(*) FILTER (WHERE f.rated AND h.latest_rating >= 7) AS relevant
    FROM user_movie_history h
    CROSS JOIN LATERAL (SELECT
        h.last_recorded_rating_at > s.served_at
            AND h.last_recorded_rating_at <= s.served_at + interval '7 days' AS rated,
        h.last_recorded_watch_at > s.served_at
            AND h.last_recorded_watch_at <= s.served_at + interval '7 days' AS watched,
        s.recommendations @> jsonb_build_array(jsonb_build_object('movie_id', h.movie_id)) AS rec
    ) f
    WHERE h.user_id = s.user_id
      AND (h.last_recorded_rating_at > s.served_at OR h.last_recorded_watch_at > s.served_at)
) m
WHERE s.served_at >= '2026-11-20' AND s.served_at < '2026-12-02'
  AND hashtext(s.user_id)::bigint % :mod = 0
GROUP BY s.user_id, s.model_route;

CREATE TEMP TABLE pu AS
SELECT p.*, regexp_replace(p.model_route, '^cost_aware:', '') AS model, u.gender, u.age
FROM per_user p JOIN users u USING (user_id)
WHERE u.gender IS NOT NULL;
ANALYZE pu;

-- mean ± 95% CI half-width, in percent
CREATE FUNCTION pg_temp.ci(m numeric, se double precision) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT round(100 * m, 2) || ' ± ' || round((196 * coalesce(se, 0))::numeric, 2)
$$;

CREATE TEMP TABLE grp AS
WITH pop AS (
    SELECT 'all users' AS population, * FROM pu
    UNION ALL
    SELECT 'adults 18+', * FROM pu WHERE age >= 18
)
SELECT population, model, gender,
       count(*) AS users, sum(serves) AS serves,
       avg(precision_at_20) AS p, stddev_samp(precision_at_20) / sqrt(count(*)) AS p_se,
       avg(recall_at_20) AS r, stddev_samp(recall_at_20) / sqrt(count(recall_at_20)) AS r_se,
       count(recall_at_20) AS recall_users,
       avg(bad_at_20) AS b, stddev_samp(bad_at_20) / sqrt(count(*)) AS b_se,
       avg(watched_at_20) AS w, stddev_samp(watched_at_20) / sqrt(count(*)) AS w_se
FROM pop
GROUP BY 1, 2, 3;

\echo '\n== 0. Sanity: totals (serves, hits, bad, relevant) per model'
SELECT model, count(DISTINCT user_id) AS users, sum(serves) AS serves,
       sum(hits) AS hits, sum(bad) AS bad, sum(relevant) AS relevant_ratings
FROM pu GROUP BY 1 ORDER BY 3 DESC;

\echo '\n== 1. Metrics by model and gender (% ± 95% CI; mean over users)'
SELECT population, model, gender, users, serves,
       pg_temp.ci(p, p_se) AS precision_at_20,
       pg_temp.ci(r, r_se) AS recall_at_20, recall_users,
       pg_temp.ci(b, b_se) AS bad_at_20,
       pg_temp.ci(w, w_se) AS watched_at_20
FROM grp
ORDER BY population DESC, model, gender;

\echo '\n== 2. Gender gap F minus M (percentage points ± 95% CI; * = CI excludes 0)'
SELECT f.population, f.model,
       pg_temp.ci(f.p - m.p, sqrt(f.p_se ^ 2 + m.p_se ^ 2))
         || CASE WHEN abs(f.p - m.p) > 1.96 * sqrt(f.p_se ^ 2 + m.p_se ^ 2) THEN ' *' ELSE '' END AS precision_gap,
       pg_temp.ci(f.r - m.r, sqrt(f.r_se ^ 2 + m.r_se ^ 2))
         || CASE WHEN abs(f.r - m.r) > 1.96 * sqrt(f.r_se ^ 2 + m.r_se ^ 2) THEN ' *' ELSE '' END AS recall_gap,
       pg_temp.ci(f.b - m.b, sqrt(f.b_se ^ 2 + m.b_se ^ 2))
         || CASE WHEN abs(f.b - m.b) > 1.96 * sqrt(f.b_se ^ 2 + m.b_se ^ 2) THEN ' *' ELSE '' END AS bad_gap,
       pg_temp.ci(f.w - m.w, sqrt(f.w_se ^ 2 + m.w_se ^ 2))
         || CASE WHEN abs(f.w - m.w) > 1.96 * sqrt(f.w_se ^ 2 + m.w_se ^ 2) THEN ' *' ELSE '' END AS watched_gap
FROM grp f JOIN grp m ON m.population = f.population AND m.model = f.model AND m.gender = 'M'
WHERE f.gender = 'F'
ORDER BY f.population DESC, f.model;

\echo '\n== 3. Cost-aware experiment arms separately (all users)'
SELECT model_route, gender, count(*) AS users, sum(serves) AS serves,
       pg_temp.ci(avg(precision_at_20), stddev_samp(precision_at_20) / sqrt(count(*))) AS precision_at_20,
       pg_temp.ci(avg(recall_at_20), stddev_samp(recall_at_20) / sqrt(count(recall_at_20))) AS recall_at_20,
       pg_temp.ci(avg(bad_at_20), stddev_samp(bad_at_20) / sqrt(count(*))) AS bad_at_20
FROM pu GROUP BY 1, 2 ORDER BY 1, 2;
