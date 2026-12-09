# Women's popularity boost experiment

Replaces the cost-aware experiment with an A/B test of a popularity fallback tuned
for women. Code: `src/experimentation/women_boost.py`,
`src/service/women_boost_treatment.py`; tests: `src/tests/test_women_boost.py`.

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

## What the Treatment does

For **women** in the Treatment arm whose request lands on the **popularity
fallback**, it takes the top 100 movies from the existing popularity scores (after
the age filter and history exclusions) and reorders them by

    score = popularity + 0.2 * ln(movie's share of all 7+ ratings given by women)

then serves the top 20. Everyone else is untouched: men and users with no gender are
not enrolled, and women whose request uses the LLM or SVD route get the normal list
(the assignment is kept for intention-to-treat, with no exposure on that serve).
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

## Switch over on the VM

Work from `/home/the-neural-network`. `.env` needs `sudo`. Do these after the code
containing this feature is merged and deployed.

```sh
export DEPLOY_TAG="$(cat state/deployed-commit.txt)"
py() {
  sudo DEPLOY_TAG="$DEPLOY_TAG" docker compose -p the-neural-network --profile live \
    run --rm --no-deps -T --pull never cold-start-worker python "$@"
}
psql_db() {
  docker exec -i the-neural-network-database-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -P pager=off'
}
```

**1. Find the running experiment and its model version.**

```sh
psql_db <<'SQL'
SELECT experiment_id, name, status, starts_at, control_version, treatment_policy
FROM experiments ORDER BY created_at;
SQL
sudo grep -E '^(EXPERIMENTS_ENABLED|EXPERIMENT_ID|COST_AWARE_TREATMENT_ENABLED|CONTROL_MODEL_VERSION|TREATMENT_MODEL_VERSION)=' .env
export OLD_ID=<cost-aware experiment_id>
export OLD_START=<its starts_at, e.g. 2026-11-19T00:00:00Z>
export MODEL=<CONTROL_MODEL_VERSION from .env>
```

Both arms must use the same model: `TREATMENT_MODEL_VERSION` must equal
`CONTROL_MODEL_VERSION`. If it doesn't, set it to match in step 4.

**2. End the cost-aware experiment and save its final report.** Completing it stops
its Treatment immediately; until step 4, everyone gets normal Control serving.

```sh
py - <<PY
from datetime import UTC, datetime
from uuid import UUID
from src.database.interactions import experiments
from src.database.schemas import ExperimentLifecycleUpdate
row = experiments.transition(ExperimentLifecycleUpdate(
    experiment_id=UUID("$OLD_ID"), status="completed", occurred_at=datetime.now(UTC)))
print(row.name, row.status)
PY
py -m src.experimentation.report_cli --experiment-id "$OLD_ID" \
  --start "$OLD_START" --end "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --persist --json \
  > ~/cost_aware_final_report.json
head -c 400 ~/cost_aware_final_report.json
```

**3. Create the women's boost experiment.** All eligible women are enrolled, half
in each arm.

```sh
py - <<PY
from datetime import UTC, datetime
from src.database.interactions import experiments
from src.database.schemas import ExperimentCreate
from src.experimentation.women_boost import POLICY, WomenBoostConfig, load_scores, treatment_version
row = experiments.create(ExperimentCreate(
    name="women-popularity-boost", status="running", starts_at=datetime.now(UTC),
    control_policy="legacy+age_filter_v1", control_version="$MODEL",
    treatment_policy=POLICY,
    treatment_version=treatment_version("$MODEL", WomenBoostConfig(), load_scores()),
    traffic_allocation="1", treatment_allocation="0.5"))
print("EXPERIMENT_ID", row.experiment_id)
PY
```

**4. Point the API at it.** Edit `.env` with `sudo` so it contains:

```
EXPERIMENTS_ENABLED=true
EXPERIMENT_ID=<id printed in step 3>
COST_AWARE_TREATMENT_ENABLED=false
WOMEN_BOOST_TREATMENT_ENABLED=true
CONTROL_MODEL_VERSION=<MODEL>
TREATMENT_MODEL_VERSION=<MODEL>
```

Then restart the API only:

```sh
sudo DEPLOY_TAG="$DEPLOY_TAG" docker compose -p the-neural-network --profile live up -d --no-deps api
```

**5. Verify** after a few minutes of traffic:

```sh
psql_db <<'SQL'
SELECT model_route, count(*) AS serves, count(experiment_assignment_id) AS exposures
FROM recommendation_serves WHERE served_at > now() - interval '10 minutes'
GROUP BY 1 ORDER BY 2 DESC;
SELECT a.variant, u.gender, count(*) FROM experiment_assignments a JOIN users u USING (user_id)
WHERE a.experiment_id = (SELECT experiment_id FROM experiments WHERE name = 'women-popularity-boost')
GROUP BY 1, 2;
SQL
```

Expect `women_boost:popularity_fallback` serves with exposures, no `cost_aware:`
routes, and assignments only for gender `F`, split about evenly. If there are no
`women_boost:` serves, check the API logs for `experiment_treatment_failed`:
`RerankingUnavailable` there is expected for women on LLM/SVD routes, but if every
treatment request fails, the version in the experiment row does not match the
running model pin.

To stop the test at any time: set `WOMEN_BOOST_TREATMENT_ENABLED=false` (or
`EXPERIMENTS_ENABLED=false`) and restart the API, or mark the experiment `paused`
or `completed` as in step 2.

## Analysis

Compare women's precision@20, recall@20, bad@20 and watched@20 between arms on
popularity-fallback serves, using the same definitions and query shape as the
audit (`~/gender_eval.sql` on the VM), grouped by
`experiment_assignments.variant` instead of model. Men's numbers should not change.
