# Feedback-loop evidence

Owner: Jace Watson. Reviewer: Nathan (`cheepsahoy`), [review on PR #96](https://github.com/jwatson8/The-Neural-Network/pull/96#discussion_r4896222618).

These artifacts contain aggregates and public movie identifiers, not user-level records. They assess server-recorded recommendation exposure. Watch/rating telemetry lacks recommendation request and click-source identifiers, so it cannot establish recommendation-caused viewing or long-term feedback-loop reduction.

| Artifact | Origin and scope |
| --- | --- |
| `initial_inventory.json` | User-supplied read-only VM inventory; supplementary route/freshness check |
| `baseline-48915800366.json` | [Baseline run](https://github.com/jwatson8/The-Neural-Network/actions/runs/48915800366), December 11 01:57:42.765872–December 12 01:57:42.765872 UTC; 745,663 available responses, 20,000 sampled, 7,690 target popularity lists |
| `deployment-evidence.json` | [Verified deployment](https://github.com/jwatson8/The-Neural-Network/actions/runs/48917723905), code `422f3da`, December 12 02:16:30 UTC; Linux/Docker checks and human-review link |
| `live-probe-48918385422.json` | Compact summary/comparison from the [immediate application probe](https://github.com/jwatson8/The-Neural-Network/actions/runs/48918385422), 02:16:31–02:18:51 UTC; 472/472 target requests applied |
| `post-48918870016.json` | Full [post-deployment audit](https://github.com/jwatson8/The-Neural-Network/actions/runs/48918870016), December 12 02:16:31–02:23:31.427886 UTC; 4,096 responses, 1,528 target lists |
| `comparison-48918870016.json` | Same run; largest shared checkpoint is 1,000 target requests per window, plus paired reconstruction on all 1,528 post requests |

Both full audits use the frozen model reference SHA `c95e287cb544bf5bd1430bf2621d9726f935d7a0eb0243f8cb46001972f5afea`. The source route records also show the same model version, `daily-2026-12-07`. Deployment changed serving policy rather than model weights.

From the repository root, reproduce the saved comparison without production access:

```bash
python -m src.feedback_loops.compare \
  planning/Milestone4/analysis/feedback_loops/baseline-48915800366.json \
  planning/Milestone4/analysis/feedback_loops/post-48918870016.json
```

This was recomputed locally and exactly matched the production comparison. Re-querying raw production windows additionally requires retained source rows and database access; the saved files do not provide user-level sampling data.

The target cohort is pure popularity fallback without a recorded experiment assignment; post-rollout provenance additionally excludes assigned experiments even if their exposure FK is absent. Before rollout, missing assignment linkage remains an imperfect proxy. Compare catalog coverage at equal request counts. The paired reconstruction replaces the exploratory final title with the logged original final title for the same requests; it is an exposure reference, not a counterfactual engagement estimate.

The post window is seven minutes and mostly adults (1,513/1,528 target requests). Source playback ingestion remained approximately two hours behind, and no charges from the post window had arrived. Do not interpret the zero retrieved post charges as zero watching or cost. Concentration remained above the monitoring threshold after mitigation.

See [the owned report](../../jace_feedback_loops.md) for findings and [the rollout runbook](../../../../deployment/FEEDBACK_LOOPS.md) for manual/scheduled audit and rollback instructions. Six-hour monitoring does not require waiting six hours to run a manual audit.
