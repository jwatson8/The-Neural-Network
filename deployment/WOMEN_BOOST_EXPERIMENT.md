# Women's popularity boost experiment

Replaces the cost-aware experiment, automatically on deploy, with an A/B test of a popularity fallback tuned
for women. Code: `src/experimentation/women_boost.py`,
`src/service/women_boost_treatment.py`, `src/experimentation/active.py`; tests:
`src/tests/test_women_boost.py`, `src/tests/test_experiment_sync.py`.

## Why

A 2026-12-09 audit of serves from 2026-11-20 to 2026-12-01 (7-day rating window,
good = rating 7–10) found that only `popularity_fallback` treats women worse:

| popularity_fallback | Women | Men |
|---|---|---|
| precision@20 | 8.97% | 9.67% |
| recall@20 | 70.2% | 72.0% |
| watched@20 | 14.1% | 15.0% |

`llm_content` and `collaborative_svd` showed no meaningful gap. The fallback list is
a frozen popularity vector from the course starter data (1,050 users, 86% men,
early 2025) and is never updated.

## Who is in the experiment

Only women (stored gender `F`) can be enrolled. A fixed, hashed **50% of women**
are enrolled the first time they request recommendations after the experiment
starts (`traffic_allocation: "0.5"`), and those are split in half
(`treatment_allocation: "0.5"`): **25% of women in Treatment, 25% in Control**.
The other 50% of women, all men and all users with no gender are not enrolled and
get today's list. Assignments are sticky: a woman keeps her arm on every request.

## What the Treatment does

For **women** in the Treatment arm whose request lands on the **popularity
fallback**, it takes the top 100 movies from the existing popularity scores (after
the age filter and history exclusions) and reorders them by

    score = popularity + 0.2 * ln(movie's share of all 7+ ratings given by women)

then serves the top 20 (route `women_boost:popularity_fallback`). Treatment women
whose request uses the LLM or SVD route get the normal list, recorded as a fulfilled
Treatment serve with route `women_boost_passthrough:<route>`, so both arms record
an exposure on every serve. Everyone else is untouched.
Nothing is retrained; the boost scores are a static file.

The boost file `src/experimentation/data/women_popularity_boost.json` holds only
movie IDs and scores. It was built from per-movie rating counts by gender (live
ratings 2026-11-17 to 2026-12-08):

```sh
python -m src.experimentation.women_boost build --counts women_lift_counts.csv
```

Offline, on the starter-data popularity order, the women's top 20 keeps 14 of
today's 20 movies and raises women's 7+ ratings on the list by about 14%. That
estimate is in-sample and shaped by the current list being shown; the experiment
is the real test.

## How the switch happens

The experiment to run is declared in `deployment/experiment.json`. On every deploy,
the one-shot `experiment-sync` compose job (`python -m src.experimentation.active sync`)
runs before the API starts and:

1. ends every other running or paused experiment (cost-aware, this time) by marking
   it `completed`. No final report is written during the deploy: the generic report
   scans `stream_events` and can take many minutes, which once held the API down
   past the deploy timeout (2026-12-10). Generate one later, if wanted, with
   `python -m src.experimentation.report_cli --persist`, or pass `--report` to the
   sync/end command when running it by hand.
2. creates `women-popularity-boost` (running from now, 50% of women enrolled, half
   in each arm) for the pinned model, or leaves it unchanged if it already exists, so
   redeploys are safe.

The API then serves the experiment of that name. There is no `EXPERIMENT_ID` or
per-treatment flag in `.env` any more. The job stops the deploy, before ending
anything, if the model pins are missing or differ, or if an experiment of the same
name exists with different settings (declare a new name for a changed experiment).

To switch experiments later, change `deployment/experiment.json` in a PR and deploy.
A declared experiment that has already ended (for example with
`end_experiment.sh`) stays ended on later deploys; it never reopens.
`{"name": null}` ends every experiment and starts none. `EXPERIMENTS_ENABLED=false`
in `.env` is the emergency off switch: the job then does nothing and the API serves
Control.

## Ending it early (planned: after one day)

The experiment runs until something ends it. To end it outside the deploy cycle,
on the VM from the repository checkout:

```sh
sudo bash deployment/end_experiment.sh
```

It asks for confirmation, then marks `women-popularity-boost` completed (no final
report), using the image that is already running. The API serves Control
from the next request; nothing restarts. Re-running it is harmless. Expect
`"action": "ended"` in the output. Later deploys keep it ended, so
`deployment/experiment.json` can be updated in the next ordinary PR.

The generic report (`report_cli`) covers cost and engagement, not precision@20;
see Analysis below.

## Deploying on the VM

Work from `/home/the-neural-network`. `.env` needs `sudo`.

**1. Before deploying, check `.env` once.** It needs:

```
EXPERIMENTS_ENABLED=true
CONTROL_MODEL_VERSION=<model version>
TREATMENT_MODEL_VERSION=<the same model version>
```

```sh
sudo grep -E '^(EXPERIMENTS_ENABLED|CONTROL_MODEL_VERSION|TREATMENT_MODEL_VERSION)=' .env
```

Both arms must serve the same model, so the two versions must be equal. The old
`EXPERIMENT_ID` and `COST_AWARE_TREATMENT_ENABLED` lines are now ignored; delete them
if you like.

**2. Deploy as usual.** Then read what the sync did:

```sh
export DEPLOY_TAG="$(cat state/deployed-commit.txt)"
sudo DEPLOY_TAG="$DEPLOY_TAG" docker compose -p the-neural-network --profile live logs experiment-sync
```

Expect `"ended": ["<cost-aware name>"]` and
`"action": "created"`. A later deploy prints `"action": "unchanged"`. If the job
failed, its last line says why, and the API was not restarted.

**3. Verify** after a few minutes of traffic:

```sh
psql_db() {
  docker exec -i the-neural-network-database-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -P pager=off'
}
psql_db <<'SQL'
SELECT name, status, starts_at, ends_at, treatment_policy FROM experiments ORDER BY created_at;
SELECT model_route, count(*) AS serves, count(experiment_assignment_id) AS exposures
FROM recommendation_serves WHERE served_at > now() - interval '10 minutes'
GROUP BY 1 ORDER BY 2 DESC;
SELECT a.variant, u.gender, count(*) FROM experiment_assignments a JOIN users u USING (user_id)
WHERE a.experiment_id = (SELECT experiment_id FROM experiments WHERE name = 'women-popularity-boost')
GROUP BY 1, 2;
SQL
```

Expect cost-aware `completed`, `women-popularity-boost` `running`,
`women_boost:popularity_fallback` and `women_boost_passthrough:llm_content` serves
with exposures, no `cost_aware:` routes, and assignments only for gender `F`, split
about evenly between arms and growing toward about 50% of active women.
`experiment_treatment_failed` warnings in the API logs mean a real failure; if
*every* treatment request fails, the experiment's model version does not match the
running model pin.

## Analysis

Wait until 7 days after the experiment ends, so every serve has its full rating
window. Ratings and watches come from `user_movie_history` (kept permanently);
do not use `stream_events`, which keeps only 4 days.

Compare women's precision@20, recall@20, bad@20 and watched@20 between arms on
popularity-fallback serves (Control `popularity_fallback`, Treatment
`women_boost:popularity_fallback`, both with an exposure), using the same definitions and query shape as the
audit (`~/gender_eval.sql` on the VM), grouped by
`experiment_assignments.variant` instead of model. Men's numbers should not change.
