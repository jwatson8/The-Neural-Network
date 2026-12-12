# Owned feedback-loop analysis and mitigation

**Owner:** Jace Watson. **Reviewer:** Nathan (`cheepsahoy`),
review requested on [PR #96](https://github.com/jwatson8/The-Neural-Network/pull/96). A completed human review is not yet claimed.

The production baseline is measured; deployment and post-deployment assessment
are still pending in this draft.

The first real VM inventory, ending 2026-12-12 01:38:45 UTC, contains 745,738
requests in 24 hours: 751 SVD-based (0.10%), 311,045 popularity-based (41.71%)
and 433,942 LLM-content-based (58.19%), including the women's-experiment
passthrough/boost routes in their underlying categories. The active artifact is
`daily-2026-12-07`. Thus SVD enrollment is small, while popularity remains a
substantial serving pathway. This is a separate coverage bottleneck that our
mitigation does not claim to solve. The latest retained interaction/charge is
about 1h50m behind the inventory timestamp; early post-deployment viewing
outcomes will be incomplete. Source: `analysis/feedback_loops/initial_inventory.json`.

We audit the popularity → exposure → observed interactions → training cycle
using the process in `feedback_loop_risks.md`. The primary exposure unit is one
movie occupying a slot in a recorded ranked response. Ordered arrays preserve
rank. Exposure is an opportunity, not proof of playback or relevance. A watch
not observed for an unexposed movie is not a negative label.

**Fundamental attribution limitation.** The telemetry does not establish that
a user *used* our recommendation: watch/rating events lack the recommendation
request ID, clicked rank and referral source. Matching a later interaction to
the same user/movie within a time window can count an organic choice as a
recommendation outcome. The existing [rating-attribution helper](https://github.com/jwatson8/The-Neural-Network/blob/main/src/database/interactions/rating_attributions.py)
uses this heuristic; its repository default is 24 hours, not seven days. It
does not identify incremental viewing caused by the recommendation. We therefore
cannot demonstrate from these records that this mitigation improves preference,
changes viewing behavior, or breaks a long-term reinforcing feedback loop.

The narrower observable outcome is the distribution of lists our API records
returning. This supports an exposure-based risk analysis and post-deployment
assessment, not an engagement-effect claim. All slots count equally even though
rank 20 may receive less attention. Closing the attribution gap would require
client rendering/click/playback-source events carrying request ID, movie and
rank, plus an appropriate causal design. Server-side logging alone cannot add
this missing client evidence, and a source-linked click still would not by itself
prove incremental viewing.

The implementation in [exposure audit](https://github.com/jwatson8/The-Neural-Network/blob/feature/m4-feedback-loops/src/feedback_loops/audit.py) takes a fixed UTC window,
counts all routes/model versions, and samples at most 20,000 lists by a
deterministic MD5 ordering of request UUIDs. It exports aggregates and public
movie identifiers, not user-level records. A reference artifact freezes the
catalog and its most-popular 20% (by bundle popularity, ties by ID).

We measure slot-concentration HHI (`sum(movie exposure share²)`), share of slots
occupied by the 20 most-exposed titles, reference-tail exposure share, and catalog
coverage. Equal-request checkpoints avoid comparing unique-title coverage at
different sample sizes. We separately inspect licensing-charge distributions and
their freshness. Charges represent the ingestion implementation's first watch or
watch after a 24-hour gap, not every play or causal conversions. We report latency
and mean known recommended-title licensing price; the latter is a price proxy,
not actual spending or candidate user utility.

The [baseline audit run](https://github.com/jwatson8/The-Neural-Network/actions/runs/48915800366)
measured 2026-12-11 01:57:42 through 2026-12-12 01:57:42 UTC: 745,663 recorded
responses, with 20,000 sampled and 7,690 non-experiment popularity lists. Those
lists exposed 78/2,569 titles (3.04% catalog coverage), had HHI 0.03065, and gave
71.02% of their slots to the 20 most-exposed titles. Reference-tail exposure was
0%. This demonstrates concentrated exposure, not causal amplification by
retraining. Their p95 recorded serving duration was 40.34ms, with no sampled
responses reaching 600ms. The recorded-charge distribution gave 83.54% to the
reference head, but ingestion was approximately 1h55m behind the audit; it cannot
establish exposure-caused viewing. Full aggregates and equal-request checkpoints:
`analysis/feedback_loops/baseline-48915800366.json`.

[exploration policy](https://github.com/jwatson8/The-Neural-Network/blob/feature/m4-feedback-loops/src/service/feedback_exploration.py) implements `popularity_tail_slot_v1`: retain
ranks 1–19 and uniformly sample an unseen, age-eligible title outside the model's
top 20% popularity head for rank 20. One slot is a chosen 5% list-position budget,
not an empirically optimized weight. SVD and LLM-content lists, assigned
experiments, short lists and requests without eligible candidates are preserved.
The API uses the same age mask and excludes both trained and live history.

An additive nullable `recommendation_serves.feedback_metadata` column records
the policy, application/skip reason, age bracket, original last movie, selected
movie, pool size and conditional probability `1/pool_size`. That probability
describes only the exploratory slot conditional on the filtered pool; it is not
a propensity for the full list, and no inverse-propensity utility estimate is
claimed. [comparison implementation](https://github.com/jwatson8/The-Neural-Network/blob/feature/m4-feedback-loops/src/feedback_loops/compare.py) reconstructs the unchanged list for a
paired mechanical exposure comparison on the same requests.

Production deployment and before/post results are pending. The change is enabled
by the Compose default `FEEDBACK_EXPLORATION_ENABLED=true`; rollback sets it false
and recreates the API. The audit workflow checks every six hours and can be run
manually. It reports concentration warnings at ≥100 sampled target requests and
≥50% of slots occupied by 20 titles. Those are operational review thresholds,
not causal proof. It also flags policy errors and ≥600ms sampled responses.

The trade-offs are reduced relevance at one low-ranked slot, additional
provenance storage, and incomplete protection for other ranking routes. Short
post windows, experiment/age/traffic mix, delayed telemetry and model changes
limit before/post attribution. Improvements in exposure coverage do not establish
better satisfaction, increased SVD enrollment, a successful future promotion, or
removal of a long-term feedback loop.
