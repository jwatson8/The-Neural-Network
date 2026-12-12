# Owned feedback-loop analysis and mitigation

**Owner:** Jace Watson. **Reviewer:** Nathan (`cheepsahoy`), review requested;
review completion and PR link will be recorded with the measured results.

This is a working analysis until baseline and post-deployment evidence are
attached. It must not be submitted as proof of deployment or effectiveness.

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

The implementation in `src/feedback_loops/audit.py` takes a fixed UTC window,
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

`src/service/feedback_exploration.py` implements `popularity_tail_slot_v1`: retain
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
claimed. `src/feedback_loops/compare.py` reconstructs the unchanged list for a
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
