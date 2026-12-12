-- Did Treatment women actually get different popularity lists from Control women?
-- Read-only against real tables; temp objects vanish when psql exits.
-- Same period and serves as 3_experiment_precision.sql (popularity_fallback, enrolled women).
--   psql -f 4_experiment_lists.sql        (optional: -v stop='2026-12-11 18:30')
\set ON_ERROR_STOP on
\pset pager off
SET TIME ZONE 'America/New_York';
SET statement_timeout = '30min';

\if :{?exp}  \else \set exp  '9c594000-716a-495b-8a0a-ff9968f5129a' \endif
\if :{?stop} \else \set stop '2026-12-11 17:00' \endif
SELECT min(assigned_at) AS start FROM experiment_assignments WHERE experiment_id = :'exp' \gset
SELECT least(:'stop'::timestamptz, now(),
             coalesce(e.ends_at,
                      CASE WHEN e.status IN ('completed', 'aborted') THEN e.updated_at END,
                      'infinity')) AS cutoff
FROM experiments e WHERE e.experiment_id = :'exp' \gset
\echo 'Serves from' :start 'to' :cutoff '(Eastern)'

-- One row per recommended movie: arm, serve, position (1-20), movie.
CREATE TEMP TABLE lr AS
SELECT a.variant AS arm, s.request_id, r.pos::int AS pos, r.item->>'movie_id' AS movie_id
FROM recommendation_serves s
JOIN experiment_assignments a ON a.experiment_id = :'exp' AND a.user_id = s.user_id
CROSS JOIN LATERAL jsonb_array_elements(s.recommendations) WITH ORDINALITY AS r(item, pos)
WHERE s.served_at >= :'start' AND s.served_at < :'cutoff'
  AND s.model_route IN ('popularity_fallback', 'women_boost:popularity_fallback');
ANALYZE lr;

-- Each serve's list as one text value, to find each arm's most common list.
CREATE TEMP TABLE lists AS
SELECT arm, request_id, string_agg(movie_id, ' | ' ORDER BY pos) AS list
FROM lr GROUP BY 1, 2;

CREATE TEMP TABLE modal AS
SELECT DISTINCT ON (arm) arm, list, count(*) AS n
FROM lists GROUP BY arm, list ORDER BY arm, count(*) DESC;

\echo '\n== 1. How uniform each arm''s lists are'
\echo 'Popularity lists differ between users only by already-seen and age-blocked movies.'
SELECT l.arm, count(*) AS serves, count(DISTINCT l.list) AS distinct_lists,
       round(100.0 * count(*) FILTER (WHERE l.list = m.list) / count(*), 1) AS pct_most_common_list
FROM lists l JOIN modal m USING (arm) GROUP BY 1 ORDER BY 1;

\echo '\n== 2. Most common list in each arm, position by position'
SELECT pos, c.movie_id AS control, t.movie_id AS treatment,
       CASE WHEN c.movie_id = t.movie_id THEN ''
            WHEN t.movie_id = ANY (string_to_array((SELECT list FROM modal WHERE arm = 'control'), ' | '))
            THEN 'moved' ELSE 'NEW' END AS treatment_change
FROM (SELECT ordinality AS pos, movie_id FROM modal,
      unnest(string_to_array(list, ' | ')) WITH ORDINALITY AS u(movie_id, ordinality)
      WHERE arm = 'control') c
FULL JOIN (SELECT ordinality AS pos, movie_id FROM modal,
      unnest(string_to_array(list, ' | ')) WITH ORDINALITY AS u(movie_id, ordinality)
      WHERE arm = 'treatment') t USING (pos)
ORDER BY pos;

SELECT cardinality(ARRAY(
         SELECT unnest(string_to_array((SELECT list FROM modal WHERE arm = 'control'), ' | '))
         INTERSECT
         SELECT unnest(string_to_array((SELECT list FROM modal WHERE arm = 'treatment'), ' | '))
       )) AS movies_in_both_most_common_lists;

\echo '\n== 3. Average overlap: movies a Treatment list shares with the Control most common list'
SELECT round(avg(shared), 2) AS avg_shared_of_20, min(shared), max(shared)
FROM (SELECT l.request_id,
             cardinality(ARRAY(SELECT unnest(string_to_array(l.list, ' | '))
                               INTERSECT
                               SELECT unnest(string_to_array(m.list, ' | ')))) AS shared
      FROM lists l, modal m WHERE l.arm = 'treatment' AND m.arm = 'control') x;

\echo '\n== 4. Movies whose exposure changed most (% of serves containing it, average position)'
WITH per AS (
    SELECT movie_id,
           100.0 * count(*) FILTER (WHERE arm = 'control')
                 / (SELECT count(*) FROM lists WHERE arm = 'control') AS pct_control,
           100.0 * count(*) FILTER (WHERE arm = 'treatment')
                 / (SELECT count(*) FROM lists WHERE arm = 'treatment') AS pct_treatment,
           avg(pos) FILTER (WHERE arm = 'control') AS pos_control,
           avg(pos) FILTER (WHERE arm = 'treatment') AS pos_treatment
    FROM lr GROUP BY 1
)
SELECT movie_id, round(pct_control, 1) AS pct_control, round(pct_treatment, 1) AS pct_treatment,
       round(pos_control, 1) AS pos_control, round(pos_treatment, 1) AS pos_treatment
FROM per
ORDER BY abs(pct_treatment - pct_control) DESC, movie_id
LIMIT 25;
