-- Women's popularity boost, popularity_fallback route only: how well recommendations fit
-- Treatment women, Control women and men over the experiment period.
-- Read-only against real tables; temp objects vanish when psql exits.
--
-- Run on the VM (defaults below; override any of them with -v):
--   psql -f 3_experiment_precision.sql
--   psql -v stop='2026-12-11 18:30' -f 3_experiment_precision.sql
-- All times are US Eastern (America/New_York), in input and output.
--
-- Serves: popularity_fallback lists only (Treatment women's are women_boost:popularity_fallback).
-- Groups (by the user's assignment in this experiment, i.e. intent-to-treat):
--   women: treatment    enrolled women, Treatment arm (boosted list)
--   women: control      enrolled women, Control arm (normal list)
--   women: not enrolled the other 50% of women (sanity check: should look like control)
--   men                 never enrolled, always the normal list
--
-- Period: serves and ratings from :start (default: first assignment) to :stop (or now).
-- precision@20 (sections 1-2): per serve, hits / 20, where a hit is a recommended movie
--   the user rated 7-10 any time after that serve and before the period ends.
-- fit (section 3): per user, of the movies they rated 7-10 during the period, the share
--   the popularity list had recommended to them before they rated it.
-- Both are averaged per user first, then across users; 95% CI = 1.96 * standard error.
-- Serves late in the period have less time to collect ratings; this lowers every
-- group's numbers alike (groups are served over the same hours), so comparisons hold.
\set ON_ERROR_STOP on
\pset pager off
SET TIME ZONE 'America/New_York';
SET statement_timeout = '60min';
SET work_mem = '256MB';

\if :{?exp}     \else \set exp     '9c594000-716a-495b-8a0a-ff9968f5129a' \endif
-- Start of the period. Default: the experiment's first assignment, i.e. when the API
-- actually began serving it (it only picks up the experiment when it restarts).
\if :{?start} \else
  SELECT min(assigned_at) AS start FROM experiment_assignments WHERE experiment_id = :'exp' \gset
\endif
-- End of the period, Eastern time.
\if :{?stop}    \else \set stop    '2026-12-11 17:00' \endif
-- Score 1 in :men_mod men (1 = all men). Raise it (e.g. 5) if the run is too slow.
\if :{?men_mod} \else \set men_mod 1 \endif

-- Ratings count until :stop (or now). Serves count until then too, or until the
-- experiment ended, if earlier (after that, Treatment women got the normal list).
SELECT least(:'stop'::timestamptz, now()) AS period_end,
       least(:'stop'::timestamptz, now(),
             coalesce(e.ends_at,
                      CASE WHEN e.status IN ('completed', 'aborted') THEN e.updated_at END,
                      'infinity')) AS cutoff,
       e.status
FROM experiments e WHERE e.experiment_id = :'exp' \gset
\echo 'Experiment status:' :status
\echo 'Serves from' :start 'to' :cutoff '; ratings counted until' :period_end '(Eastern)'

\echo '\nStep 1/4: selecting popularity_fallback serves...'
CREATE TEMP TABLE ex_serves AS
SELECT s.request_id, s.user_id, s.served_at, s.recommendations,
       CASE a.variant WHEN 'treatment' THEN 'women: treatment'
                      WHEN 'control'   THEN 'women: control'
                      ELSE CASE u.gender WHEN 'F' THEN 'women: not enrolled' ELSE 'men' END
       END AS grp
FROM recommendation_serves s
JOIN users u ON u.user_id = s.user_id
LEFT JOIN experiment_assignments a ON a.experiment_id = :'exp' AND a.user_id = s.user_id
WHERE s.served_at >= :'start' AND s.served_at < :'cutoff'
  AND s.model_route IN ('popularity_fallback', 'women_boost:popularity_fallback')
  AND (u.gender = 'F' OR (u.gender = 'M' AND abs(hashtext(s.user_id)) % :men_mod = 0));
ANALYZE ex_serves;

\echo 'Step 2/4: counting hits...'
-- One row per recommended movie per serve.
CREATE TEMP TABLE ex_recs AS
SELECT s.request_id, s.user_id, s.served_at, r->>'movie_id' AS movie_id
FROM ex_serves s CROSS JOIN LATERAL jsonb_array_elements(s.recommendations) r;
CREATE INDEX ON ex_recs (user_id, movie_id);
ANALYZE ex_recs;

CREATE TEMP TABLE ex_hits AS
SELECT x.request_id, count(h.movie_id) AS hits
FROM ex_recs x
LEFT JOIN user_movie_history h
       ON h.user_id = x.user_id AND h.movie_id = x.movie_id
      AND h.latest_rating >= 7
      AND h.last_recorded_rating_at > x.served_at
      AND h.last_recorded_rating_at <= :'period_end'
GROUP BY x.request_id;

\echo 'Step 3/4: precision per user...'
CREATE TEMP TABLE ex_user AS
SELECT s.grp, s.user_id, count(*) AS serves, avg(h.hits / 20.0) AS p
FROM ex_serves s JOIN ex_hits h USING (request_id)
GROUP BY 1, 2;

CREATE TEMP TABLE ex_grp AS
SELECT grp, count(*) AS users, sum(serves) AS serves,
       avg(p) AS p, coalesce(stddev_samp(p) / sqrt(count(*)), 0) AS se
FROM ex_user GROUP BY 1;

\echo 'Step 4/4: fit per user...'
CREATE TEMP TABLE ex_fit_user AS
SELECT u.grp, u.user_id, count(*) AS good_ratings,
       avg((EXISTS (SELECT 1 FROM ex_recs x
                    WHERE x.user_id = h.user_id AND x.movie_id = h.movie_id
                      AND x.served_at < h.last_recorded_rating_at))::int) AS fit
FROM (SELECT DISTINCT user_id, grp FROM ex_serves) u
JOIN user_movie_history h ON h.user_id = u.user_id
WHERE h.latest_rating >= 7
  AND h.last_recorded_rating_at >= :'start' AND h.last_recorded_rating_at <= :'period_end'
GROUP BY 1, 2;

CREATE TEMP TABLE ex_fit AS
SELECT grp, count(*) AS users, sum(good_ratings) AS good_ratings,
       avg(fit) AS p, coalesce(stddev_samp(fit) / sqrt(count(*)), 0) AS se
FROM ex_fit_user GROUP BY 1;

CREATE FUNCTION pg_temp.ci(m numeric, se double precision) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT round(100 * m, 2) || ' ± ' || round((196 * coalesce(se, 0))::numeric, 2)
$$;
CREATE FUNCTION pg_temp.diff(a numeric, a_se double precision, b numeric, b_se double precision)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT pg_temp.ci(a - b, sqrt(a_se ^ 2 + b_se ^ 2))
        || CASE WHEN abs(a - b) > 1.96 * sqrt(a_se ^ 2 + b_se ^ 2) THEN ' *' ELSE '' END
        || ' (' || CASE WHEN b > 0 THEN to_char(100 * (a - b) / b, 'SG990') || '%' ELSE 'n/a' END || ')'
$$;

\echo '\n== 1. precision@20 by group (% ± 95% CI)'
SELECT grp, users, serves, pg_temp.ci(p, se) AS precision_at_20
FROM ex_grp ORDER BY grp;

\echo '\n== 2. precision@20 comparisons (percentage points ± 95% CI; * = CI excludes 0; relative change in brackets)'
SELECT pg_temp.diff(t.p, t.se, c.p, c.se) AS treatment_minus_control,
       pg_temp.diff(c.p, c.se, m.p, m.se) AS control_minus_men,
       pg_temp.diff(t.p, t.se, m.p, m.se) AS treatment_minus_men,
       CASE WHEN m.p <> c.p THEN round(100 * (t.p - c.p) / (m.p - c.p)) || '%' END AS share_of_gap_closed
FROM ex_grp t, ex_grp c, ex_grp m
WHERE t.grp = 'women: treatment' AND c.grp = 'women: control' AND m.grp = 'men';

\echo '\n== 3. Fit: share of each user''s 7-10 ratings in the period that the list recommended first'
SELECT grp, users, good_ratings, pg_temp.ci(p, se) AS fit
FROM ex_fit ORDER BY grp;

SELECT pg_temp.diff(t.p, t.se, c.p, c.se) AS treatment_minus_control,
       pg_temp.diff(c.p, c.se, m.p, m.se) AS control_minus_men,
       pg_temp.diff(t.p, t.se, m.p, m.se) AS treatment_minus_men
FROM ex_fit t, ex_fit c, ex_fit m
WHERE t.grp = 'women: treatment' AND c.grp = 'women: control' AND m.grp = 'men';
