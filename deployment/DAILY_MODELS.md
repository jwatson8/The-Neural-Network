# Daily model updates

The daily container prepares and evaluates models. The **Scheduled model updates (24 hours)** GitHub workflow applies fixed gates, records the decision in PostgreSQL, and promotes eligible candidates without teammate approval. Manual evaluation and promotion remain available. Follow [incremental VM checks](MODEL_UPDATE_CHECKS.md) when testing a pipeline change.

## Enable automatic promotion once

1. Merge this change and successfully deploy latest `main` with the existing CI/deployment workflow. Do this before enabling automation: it executes the deployed VM code and running image, not an untested checkout.
2. Under repository **Settings > Secrets and variables > Actions > Variables**, create the repository variable `AUTOMATIC_MODEL_PROMOTION_ENABLED` with value `true`. This is not a secret or a VM `.env` setting. Set it to `false` to stop future automatic promotions; it does not interrupt an already-running job.
3. The workflow checks hourly at minute 17; persisted VM state permits an attempt after `MODEL_UPDATE_INTERVAL_HOURS` (default 24, supported range 24–48). An optional `MODEL_UPDATE_START_AT` is a timezone-aware start anchor. GitHub can delay scheduled runs. The job handles yesterday in Eastern time and uses the trusted deployed checkout; the runner must stay online. This workflow deliberately has no environment-review gate.

The workflow calls `bash deployment/daily_model.sh auto` from `/home/the-neural-network`. It uses both deployment/training locks, reuses yesterday's saved report or trains if absent, rechecks the fixed metric gates, and records the comparison **before** swapping the model. Database audit failure blocks promotion. `insufficient_data` or rejected candidates are normal successful no-ops; failed evaluations fail the job. Previously promoted or rolled-back dates are not promoted again. Interrupted pending promotions require explicit recovery, not an automatic retry that could overwrite evidence. A failed post-promotion audit makes the job fail without undoing a healthy model; rerunning reconciles the saved outcome with PostgreSQL.

### Where the evidence lives

- `model_logs`: append-only `event_type=test` entries named `daily_comparison_v1` and `daily_deployment_v1`. Their `test_result` JSON contains both models' NDCG/Recall scores, cohort counts, bootstrap improvement bound, p95 latency, drift, hashes, policy version and decision/outcome. Deterministic IDs prevent duplicate entries on retries. These are evaluation/deployment audit tests, not fabricated training rows. Full snapshots and artifacts remain on the VM.
- `licensing_costs`: existing actual-play cost records are summarized for the evaluation day's context, including missing costs. They are not copied into this table or treated as hypothetical candidate costs.
- `monitoring_runs`: existing time buckets supply observed positive-rating fraction and sample counts. Overlapping buckets are flagged and not combined into a rate; missing buckets are not assumed to cover the day. These metrics may combine model versions and **do not determine which candidate wins**.

Use the database interaction `model_logs.search(test_type='daily_comparison_v1')` or query `model_logs` to review decisions. Offline NDCG and SVD coverage on fixed cohorts determine promotion under the policy below. These are proxies, not an A/B experiment or a guarantee of future user behavior. Scores refer to the evaluation candidate; the promoted artifact is a separately validated final refit including yesterday. Jobs expose aggregate comparison results, never raw snapshots. Historical audits keep their original policy identifier.

## After merging and deploying

Run the existing GitHub deployment workflow on `main`. Compose now starts `daily-model-updater` alongside the existing services. It uses the same image as the API, with a 1-CPU/2-GB limit and one numerical-computing thread. There is no Docker socket inside this container. The deployment sets its UID/GID to the deployment account so it can write `artifacts/`.

Deployment runs `deployment/prepare_model_storage.py --owner-uid <deployment UID>` once as container root to prepare only `artifacts/models/`: the directory owner becomes the deployment writer, its group matches `artifacts/`, and mode 2775 preserves shared-group inheritance. It does not recursively change ownership or modify existing models. A separate check runs as the actual non-root updater and verifies create/rename/read/delete access. Every daily command repeats this write check before training. The API artifact mount stays read-only. CI reproduces an unwritable root-owned registry before testing this repair and the model swap.

The old independent container scheduler is disabled in Compose. GitHub's persisted elapsed-hour scheduler is the only automatic trigger; use the repository variable `AUTOMATIC_MODEL_PROMOTION_ENABLED` to pause it. Calendar-day windows use America/New_York and correctly handle 23/25-hour days. A completed day and its one-hour attribution tail must have elapsed before evaluation.

```bash
cd /home/the-neural-network
docker compose ps daily-model-updater
docker compose logs --tail=50 daily-model-updater
```

**Data prerequisite:** the PostgreSQL `stream_events`, `users`, and `movies` tables must contain production data. The live Kafka consumer stores validated watch/rating/account events in `stream_events` and recommendation-request evidence separately in `course_requests`. Rejected references or other invalid records are not training data. The daily job records event-type and rating drift results; missing rating evidence blocks promotion. `insufficient_data` means no evaluation-day events were selected, not necessarily that the database is empty: check the window counts and sampling metadata.

The online report also needs PostgreSQL `recommendation_serves` and `llm_usage`. The evaluator uses only cold-start profiles with `updated_at` before the test day from PostgreSQL `cold_start_profiles`. Missing historical profiles use popularity fallback in offline evaluation; it does not regenerate profiles retroactively or query live APIs. Ensure the ingestion/telemetry work populates these tables before treating the daily report as complete production evidence. Profile serving and persistence use PostgreSQL; this job does not regenerate profiles or query live APIs.

## What the job does

1. Copy the current model; verify its training cutoff precedes the test day. New models carry provenance in their bundle. For the original M0 artifact, a matching `artifacts/model.json` (model checksum plus verified M0 dataset checksums) is required. Recover that matching sidecar from the original training run if missing; do not invent a cutoff or overwrite the live model just to create one.
2. Read PostgreSQL in one repeatable-read, read-only transaction. Freeze inputs as `snapshot.json.gz`. A newest-first seed of up to 100,000 eligible events from the preceding seven days identifies recently active training users. Select up to 5,000 by lowest SHA-256 of user ID, without looking at held-out activity or ratings. For each user, query the existing `(user_id, event_time)` index for at most 3,000 raw watch/rating records from available history before the test day, also requiring `stored_at` before that day. Retain up to 20 distinct movies per user: the latest explicit rating in the scanned prefix, otherwise one watch. Repeated minutes on a movie count once. The combined history stays within 100,000 records. Twenty gives headroom above the ten-movie serving threshold; the cohort and raw scan caps bound memory and database work. These are bounded histories, not full lifetime records for every customer.
   The held-out day independently retains up to 100,000 raw events, and the following attribution hour up to 20,000; the tail cannot displace labels. Seed event types and ratings are retained separately for drift checks, so training compaction cannot create artificial drift. Seed user/movie exclusions remain in the common evaluation mask even for users outside the training cohort. Telemetry tables retain up to 20,000 records each, and the movie catalog has a 500,000-row hard limit. All limits, raw scans, history-user counts, and cap hits are recorded. Monitor disk usage; retained attempts have no automatic cleanup.
3. Combine original course history with the selected production interactions, normalize timestamps, validate references and deduplicate exact records. This fully refits the existing SVD on retained data; it is not incremental learning and does not use every database row. Rating weights, watch weight 0.25, 32 factors, random seed and content ranking formulas remain unchanged.
4. Train an evaluation candidate using only interactions **before yesterday** and, for database rows, only those stored before yesterday. Use the champion's frozen movie catalog/metadata. This prevents test-day labels, late-arriving historical records and newly edited movie metadata from entering evaluation training. Evaluate both models on yesterday. Users first observed during the test day are cold-start cases.
5. If checks pass, train a separate final refit including the selected held-out-day events and selected eligible history, excluding attribution-tail events. This refit may include new catalog metadata from the captured snapshot. Save it for promotion. **The comparison score belongs to the evaluation candidate, not this final refit.**

## Measures and decision

**Offline metric:** macro-average binary NDCG@20 (primary) and Recall@20, also split into warm/cold according to champion interaction history. **Data:** yesterday's final rating per user/movie; ratings >=7 are relevant. Pairs outside the common evaluation catalog or already seen before the day are excluded and counted. **Operationalization:** use the same eligible users, catalog and pre-day history mask for both models; mask before top-20 selection. NDCG sums `relevant/log2(rank+1)` and divides by the ideal top-20 sum. Recall divides hits by the number of eligible relevant movies. Average per user, not per event. This is a retrospective ranking proxy, not proof of how users would behave under different recommendations; exposure bias remains.

Policy `ndcg20-coverage-v4` requires **100 evaluated positive-rating users**, inference p95 below 600ms, and `no_drift` for event-type and rating distributions. The 5th percentile of 1,000 paired user-bootstrap NDCG differences (seed 42) must be positive, **or at least -0.005 with a proven SVD coverage gain** and nonzero ranking quality for both models. This explicitly accepts up to 0.005 absolute NDCG loss (on the 0–1 scale) when coverage improves; it is a chosen trade-off, not a learned constant or a guarantee about future accuracy. Missing/nonfinite bounds or a bound below -0.005 block promotion. The coverage path also requires 100 coverage users, the full retained active-user cohort, and a positive paired bootstrap lower bound on coverage gain. More training rows alone never qualify. The report and PostgreSQL audit save the policy version and `policy_parameters.max_ndcg_loss_with_coverage`; earlier decisions retain their earlier rules.

**SVD coverage:** fraction of the same active-user cohort for which each model has at least 10 distinct trained movies, using the serving routing rule. Measure every distinct user in the held-out events and retained serves; do not use the training cohort's hash ordering to subsample coverage. The paired bootstrap samples multinomial counts of user-level gains, ties and losses, which is equivalent to resampling these per-user changes and avoids large temporary vectors. Report both fractions, counts and the gain bound. This measures SVD capacity, not total personalization including saved LLM profiles. **Catalog coverage:** distinct top-20 movie IDs across the positive-rating cohort divided by the common evaluation catalog size. It is diagnostic, not a promotion gate; this comparison does not credit expanded catalogs. Both cohorts are still limited by snapshot sampling and do not represent all production requests.

Drift compares the retained raw pre-day seed distributions with the retained raw held-out day using TVD threshold 0.20 and 100 samples per window. It does not compare compacted training movie preferences against raw watch minutes. Missing evidence also blocks promotion. These conservative project policies and sampled diagnostics are not universal statistical guarantees. Microbenchmarks are not end-to-end production latency, and repeated daily comparisons are not controlled online experiments.

**Online metric:** fraction of recorded successful recommendation serves followed by a matching watch start within 60 minutes. A watch start means `minute_index=0`, deduplicated by user/movie/time. Attribute to the most recent preceding serve, and count a serve at most once. Read a one-hour tail after midnight so late-day requests get the full window. Report recorded personalized fraction and response p95, observed license costs (sum per start where metadata provides cost), LLM input/output tokens and recorded estimated LLM cost. Missing costs are counted. The serve table lacks failures: failure rate is explicitly unavailable. Missing telemetry is not evidence of zero usage. This observed report is separate from candidate offline scores.

## Read reports and run manually

```bash
# Example date; substitute the day you want to evaluate.
bash deployment/daily_model.sh run 2026-11-07
cat artifacts/daily/2026-11-07/report.json
```

Reports use `insufficient_data`, `retain_champion`, `awaiting_approval`, or `failed`. Each date is idempotent: a completed report (including a recorded failure) is not overwritten or retried endlessly. After fixing a problem, move that date's directory to a uniquely named archive before rerunning. Preserve previous attempts as evidence. For backfills, the champion must still have a training cutoff before the requested day; otherwise evaluation refuses leakage.

Use `bash deployment/daily_model.sh evaluate YYYY-MM-DD` to explicitly archive a failed or `insufficient_data` attempt and evaluate again without activation. Failed attempts go to `artifacts/failed-attempts/`; insufficient-data attempts go to `artifacts/incomplete-attempts/`. Reports that already reached a quality decision are reused. Pending/finalized promotion transactions cannot be replaced. The CLI prints counts, NDCG/Recall, coverage, drift and rejection reasons. The **Model operations and evidence** workflow exposes the same `evaluate` action; `update` remains evaluation plus conditional promotion.

After an intentional pipeline change, `bash deployment/daily_model.sh reevaluate YYYY-MM-DD` also archives an unpromoted `retain_champion` attempt under `artifacts/retained-attempts/` and creates a new attempt. This is an explicit manual action, also available as `reevaluate` in GitHub Actions. Ordinary scheduled runs never overwrite a completed rejection. Eligible candidates and pending/finalized promotions are not replaced. The old report and snapshot stay together in the archived attempt directory; their original paths describe where that historical attempt ran.

For a measurement or promotion-policy change, `bash deployment/daily_model.sh replay YYYY-MM-DD` verifies that the champion and saved snapshot checksums still match the unpromoted rejection, then reuses the frozen inputs. It archives the prior rejection, reruns training/evaluation without querying PostgreSQL for a new snapshot, and records `replayed_from` (prior attempt, commit, capture time and checksum); `prior_replay` preserves the earlier provenance chain on repeated replays. Database audit/serving checks still occur when subsequently promoting. Eligible candidates, changed champions and pending/finalized promotions cannot be replayed. The original sampling-duration field describes the original capture, not replay cost. A replay after inspecting results is a policy diagnostic; its held-out scores are not an independent confirmation of that policy on future days.

Each run retains the frozen database snapshot, original data hashes, source-code hash, champion copy/hash, evaluation artifact, metric definitions/settings, decision reasons and, when eligible, the final candidate/hash. Files under `artifacts/` stay ignored by Git. They contain user data: keep them within the team's access-controlled VM storage, not public CI artifacts. A failed job does not touch the production model; inspect its report `stage`/`error_type`, database availability and container logs.

## Approve, promote, and recover

Review the report and confirm ingestion and telemetry coverage before approving a manual update.

```bash
bash deployment/daily_model.sh promote 2026-11-07
```

Manual and automatic promotion share the existing deployment and daily locks. The writer verifies the approved refit against the report and checks that the evaluator's champion is still current. It registers the candidate and previous champion by checksum, preserves `previous.joblib`, journals the transaction in `promotion-pending.json`, and atomically publishes `model-activation.json`. That instruction contains a unique activation ID, version, target SHA-256, and expected base SHA-256. A local filesystem lock serializes the manifest replacement with the worker's final publication check. The API mount stays read-only.

The worker checks the instruction, verifies the candidate checksum and embedded version, and warms the bundle while traffic continues on the current snapshot. Every request captures one snapshot for selection, inference, and audit. The existing `/health` fields report the actual default. `activation_id`, `activation_status`, and `activation_error` report acknowledgement or an operator-safe failure code. The script requires the exact ID and loaded digest before running the existing recommendation smoke check. Only then does it update the evaluator's `model.joblib` alias, write `promotion.json`, clear the pending journal, and record the automatic outcome as before. The smoke check exercises the public route and database. If experiments are enabled it can hit a pinned arm, so the digest check and candidate warmup also matter.

```bash
bash deployment/daily_model.sh rollback 2026-11-07
```

Failed loading or smoke verification requests rollback to the previous immutable artifact. Rollback has its own activation ID and must pass the same verification before the alias and outcome are finalized. If verification fails, the transaction stays pending and new daily evaluations wait for recovery. After interruption, run rollback for the pending date under the same locks. This works before or after the forward acknowledgement, including when a worker starts from the last verified alias and reconciles the manifest. Repeating the rollback uses the same instruction. A newer promotion blocks rollback of an older transaction. Keep the manifest, lock file, registrations, and journal together. The protocol assumes a trusted writer and a local filesystem with atomic rename and advisory locking.

Older API revisions lack the activation capability and the new script refuses to promote against them. Resolve a pending transaction from an older checkout using that revision's recovery instructions before upgrading. Daily **model** updates and rollback use the existing worker. The initial API image rollout and future code deployments can recreate the single API and interrupt service.

## Register and pin experiment models

```bash
bash deployment/daily_model.sh register-champion
bash deployment/daily_model.sh register 2026-11-07
```

These commands register artifacts under the same locks without opening an experiment or switching the default. The first registers the current champion, including a matching legacy `model.json` if available. The second registers an approved refit from the daily report. `models/<sha256>.joblib` holds immutable bytes. The version registration in `models/` binds one version label to one digest and retains training metadata or a source report. Keep the registrations and matching training snapshots for provenance.

Compose defaults to disabled experiments. For a future explicitly authorized experiment, register both versions, set `EXPERIMENTS_ENABLED=true`, `CONTROL_MODEL_VERSION` and `TREATMENT_MODEL_VERSION`, and declare the experiment in `deployment/experiment.json`; the `experiment-sync` deploy job creates it (see `deployment/WOMEN_BOOST_EXPERIMENT.md`). Built-in Treatments (cost-aware, women's boost) require the same artifact in both arms to isolate reranking. The Treatment fingerprint is still derived from the pinned version and cost configuration, with weight `0.15` by default. Control uses its pinned model version as the assignment version. `experiment_models_ready` indicates whether configured pins loaded. A missing or mismatched pin uses the verified default without a fulfilled exposure. Pin changes require a new experiment configuration and a worker startup. Promotions leave the configured pins in place.

For a past recommendation, use `recommendation_serves.request_id` to find its actual `model_version` and route. Resolve that version through its immutable registration to the artifact digest and training metadata. The request log also includes its digest. For a daily model, trace the report's source and snapshot checksums to the corresponding retained run. For the original model, use the matching training sidecar. Historical serves with ambiguous labels or missing training records cannot be reconstructed from the registry alone.

## Capacity and verification

`ModelRegistry.snapshot()` captures the ready handles, default, pins, and acknowledgement. `refresh()` processes a single manifest. The worker's `watch()` applies it at startup and polls for changes.

The registry assumes the default Dockerfile configuration of one Gunicorn worker with four threads. It stages one candidate at a time and caps live handles at five, including snapshots held by in-flight requests. Budget for the default, independently pinned Control and Treatment, the previous default, and a staged candidate, with duplicates sharing a handle. Measure peak RSS and temporary deserialization and warmup allocations under request load and concurrent updater activity. The count limit does not guarantee that those bundles fit in memory. The registry never evicts a configured pin. Keep sufficient disk space for immutable artifacts and training evidence. Disk retention is an operator responsibility.

Run `python -m pytest src/tests/test_model_registry.py src/tests/test_experiment_api.py src/tests/test_daily_updates.py src/tests/test_promotion_wrapper.py` for offline coverage. The isolated Docker verification job exercises synthetic auto-promotion, retry, and rollback with continuous HTTP traffic. It writes `ci-model-traffic.json` with errors, latency, served versions, and container and worker identity. Before scheduling production updates, verify actual worker count, model memory and load time, filesystem permissions, disk space, and the public latency and availability probes. Confirm the rollout and activation contract with the deployment owner. PR CI does not access production.
