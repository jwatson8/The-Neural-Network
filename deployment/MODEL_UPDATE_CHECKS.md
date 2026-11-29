# Check model updates one step at a time

Run these Linux commands on the VM after CI passes and the updated code is deployed.
The GitHub **Model operations and evidence** workflow offers `status`, `evaluate`,
`reevaluate`, `replay`, and `update` for the same checks without SSH. Evaluation actions never activate a model.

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
- `snapshot_sampling.training_history`: selected users, distinct-movie budget, raw scan caps,
  and the number with at least ten retained movies. This is a training-input diagnostic;
  `comparison.coverage` measures actual model SVD eligibility on the active-user cohort.
- `comparison.groups.all`: at least 100 eligible users plus both models' NDCG/Recall.
- `comparison.coverage`: SVD fractions and gain bound on all active users represented
  in the snapshot (`users` equals `population_users`); it is not the selected training cohort.
- `drift`, `reason` and `reasons`: why a candidate was accepted or rejected.

`awaiting_approval` with `eligible_for_manual_promotion: true` means the measured
candidate passed the policy. The legacy status name also applies to automatic
promotion. A healthy job with `retain_champion` or `insufficient_data` is not an update.

If this day already has a rejection and you have intentionally changed the pipeline,
explicitly start a new attempt without erasing that decision:

```sh
bash deployment/daily_model.sh reevaluate "$DAY"
```

The old rejected report and inputs move together to `artifacts/retained-attempts/`.
This does not replace a candidate that already qualified or a promotion transaction.
Training cohort selection uses pre-day data only. Histories span available prior
records, bounded to 3,000 raw records and 20 distinct movies per selected user.
Watch minutes are compacted for training; raw traffic distributions are used for drift.

When only metrics changed, reuse the verified frozen snapshot instead of reading
user histories again:

```sh
bash deployment/daily_model.sh replay "$DAY"
```

This requires an unpromoted rejection and an unchanged champion, verifies the input
checksum before archiving, and records the replay's source attempt. It does not
activate a model. A `replayed_from` field distinguishes reused inputs from a new capture.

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
