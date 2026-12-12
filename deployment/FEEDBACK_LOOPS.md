# Feedback-loop analysis and rollout

Owner Jace; requested reviewer Nathan (`cheepsahoy`). The M4 specification calls
for an implemented **and deployed** mitigation plus post-deployment telemetry.
An offline replay or passing CI alone does not meet that requirement. A late,
short observation window must be reported honestly.

## Policy

`popularity_tail_slot_v1` changes only a complete 20-item `popularity_fallback`
list for a recorded user outside an assigned experiment. It retains positions
1–19 and samples position 20 uniformly from the model's remaining 80% popularity
tail after age, existing-list, trained-history and live-history exclusions.
Unknown age uses the existing strictest safety bracket. No available candidate
means no change. Assigned controls/treatments, SVD and LLM-content routes stay
unchanged. The training model and its 32 factors are not modified.

The new JSONB column `recommendation_serves.feedback_metadata` is nullable for
old rows. Its idempotent migration runs through `apply_all` before database-init.
The actual response, replaced movie, conditional slot probability and reason
are recorded together. Headers `X-Feedback-Policy` and `X-Feedback-Applied` aid
VM smoke checks. A policy error preserves the existing safe response and is
logged and counted by the audit.

## Collect an actual baseline before rollout

The CI/deployment workflow's optional **feedback_baseline** input runs only the
aggregate read-only audit, after tests and Docker pass, on the existing API
container. It does not checkout or change the production repo, train, promote,
enable exploration, or deploy a new API. It is limited to manual runs by the
repository owner on main or this feature branch. It saves
`state/feedback-audits/report-<run-id>.json` and uploads a GitHub artifact.

## Review, deploy and verify

1. Nathan leaves an actual review comment on the PR containing the analysis and
   mitigation. Record its link; do not claim a requested review is completed.
2. Merge and deploy tested main with the existing workflow. The Compose default
   enables exploration; an existing `.env` value of false overrides it. Neither
   the experiment manifest nor model aliases are changed by this feature.
3. On the VM, inspect the header and verify the database migration:

```bash
cd /home/the-neural-network
curl --fail --max-time 2 -i http://127.0.0.1:8082/recommend/1
docker compose -p the-neural-network exec -T api python - <<'PY'
from sqlalchemy import text
from src.database.database import get_engine
with get_engine().connect() as c:
    for r in c.execute(text('''
        SELECT feedback_metadata->>'reason' AS reason, count(*) AS requests
        FROM recommendation_serves WHERE served_at >= now()-interval '10 minutes'
        GROUP BY reason ORDER BY requests DESC
    ''')).mappings():
        print(dict(r))
PY
```

One request may legitimately be skipped because of its route, active experiment
or available pool. Confirm real `tail_slot` records exist rather than treating a
policy header as proof of application.

4. Leave a real observation window. There is **no six-hour waiting period**:
   the six-hour schedule is for later monitoring, and a manual audit can run at
   any time. For tonight's assessment, observe 20–30 minutes of actual traffic
   after rollout and report that short window explicitly; it cannot establish
   long-term preference or training effects. Run **Feedback-loop exposure audit** with
   label `post`, start at the rollout timestamp, and `reference_run_id` equal to
   the baseline run ID. This reuses the fixed baseline head/catalog and produces
   the comparison artifact and summary. Choose the largest shared equal-request
   checkpoint; show both sample sizes and windows. Raw catalog coverage is
   sample-size dependent.
5. Copy aggregate artifacts into `planning/Milestone4/analysis/feedback_loops/`;
   update the owned report with measured findings, side effects, evidence limits,
   deployment SHA/time and review link. Do not upload user-level records.

The scheduled audit runs every six hours on trusted deployed code, serializes
with deployment/model operations, and uploads aggregate artifacts. Its warnings
are a monitoring strategy and investigation trigger, not automatic retraining or
claims of demonstrated reinforcement. GitHub can delay scheduled runs.

## Rollback

Set `FEEDBACK_EXPLORATION_ENABLED=false` in the VM's existing `.env`, then rerun
the deployment workflow or recreate the API using its deployed image tag. This
keeps the trained model, historical responses and new provenance records intact.
Check `X-Feedback-Applied: false`. Keep the migration; older code can ignore the
nullable column.
