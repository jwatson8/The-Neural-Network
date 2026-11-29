# Check model updates one step at a time

Run these Linux commands on the VM after CI passes and the updated code is deployed.
The GitHub **Model operations and evidence** workflow offers `status`, `evaluate`,
and `update` for the same checks without SSH. `evaluate` never activates a model.

## 1. Record the serving model

```sh
cd /home/the-neural-network
curl --fail --max-time 5 http://127.0.0.1:8082/health
```

Record `model_version`, `model_sha256` and `activation_id`. Keep the existing
automatic-promotion repository variable disabled during coordinated manual tests
so a scheduled attempt cannot race with the selected day.

## 2. Evaluate a completed day without switching

```sh
DAY="$(TZ=America/New_York date -d yesterday +%F)"
bash deployment/daily_model.sh evaluate "$DAY"
curl --fail --max-time 5 http://127.0.0.1:8082/health
```

The model version and digest should be unchanged. An old failed/insufficient-data
attempt is archived automatically; this explicit action is required to rebuild
its snapshot. Existing completed quality decisions are retained. Check the output:

- `counts.fresh_day_events` and `heldout_ratings`: the test day must have labels.
- `snapshot_sampling.event_partitions`: history, heldout and attribution tail are separate.
- `comparison.groups.all`: at least 100 eligible users plus both models' NDCG/Recall.
- `comparison.coverage`: same-user SVD fractions and lower bound on gain.
- `drift`, `reason` and `reasons`: why a candidate was accepted or rejected.

`awaiting_approval` with `eligible_for_manual_promotion: true` means the measured
candidate passed the policy. The legacy status name also applies to automatic
promotion. A healthy job with `retain_champion` or `insufficient_data` is not an update.

## 3. Attempt promotion while recording continuity

```sh
python3 deployment/observe_update.py "$DAY"
curl --fail --max-time 5 http://127.0.0.1:8082/health
curl --fail --max-time 0.6 -i http://127.0.0.1:8082/recommend/1
```

This calls `auto`: it rechecks the gates, audits the decision, and activates only
an eligible candidate. It samples HTTP traffic during the attempt and saves a
new `artifacts/daily/$DAY/continuity-*.json`. A completed switch has
`promotion.json` with `status: promoted`; health reports the new version/digest
and activation ID. Request headers identify the model actually used. An experiment
may keep Control/Treatment pinned to an older model even when the default changes;
use health to inspect the default and the request header for a particular serve.

If a gate rejects the candidate, inspect the saved reasons rather than forcing
the promotion flag. The wrapper verifies loading and output and requests rollback
if activation verification fails. Manual recovery for this attempt is:

```sh
bash deployment/daily_model.sh rollback "$DAY"
```

After the manual checks, restore the repository variable
`AUTOMATIC_MODEL_PROMOTION_ENABLED` to its previous value. Scheduling remains
24 hours between scheduled attempts; manual checks do not reset that timer.
