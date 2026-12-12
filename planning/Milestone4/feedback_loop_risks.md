# Feedback-loop risks: team breadth analysis

**Owner:** Jace Watson. **Reviewer requested:** Nathan (`cheepsahoy`).

We used a world-versus-machine analysis: trace the boundary from the model's
output back to its next training inputs, list assumptions at each boundary,
then connect each assumption to available telemetry and a mitigation. The table
is the resulting process artifact.

| Boundary | Machine assumption | World behavior / failure mode | Evidence to inspect |
| --- | --- | --- | --- |
| Ranked list → user | A highly ranked movie is a useful opportunity | Visibility and rank can drive choices; a missing movie gets no such opportunity | Ordered `recommendation_serves.recommendations`, route and model version |
| Viewing → telemetry | A positive interaction indicates preference | Watches reflect availability and past exposure as well as taste; non-exposure is not dislike | Licensing-charge proxies and retained interaction timestamps; missingness and ingestion lag |
| Telemetry → training | Observed users/movies represent preferences | Frequently exposed titles can accumulate more positive user/movie pairs, while unexposed titles remain sparse | `recommender.fit`, selected training snapshots, measured serving-route shares |
| Training → next list | Better fitted scores reflect better preferences | Popularity is recomputed from positive pairs and reused by fallback and as a content-ranking term; repeated selective exposure can reinforce concentration | Frozen model-popularity head, exposure concentration over time, promotion provenance |

```mermaid
flowchart LR
  A[Popular titles ranked] --> B[More opportunity to be watched]
  B --> C[Recorded positive interactions]
  C --> D[Refit popularity / SVD]
  D --> A
  E[Unexposed titles] --> F[Sparse evidence]
  F --> E
```

The plausible harm is reduced discovery and homogenized choices, with sparse
data preventing less-exposed movies from demonstrating relevance. This is a
system-level risk even if SVD serves few requests: popularity fallback and the
content model's popularity term are also machine outputs. If promoted models do
not change, telemetry can show concentration and selective observation without
demonstrating repeated training-driven amplification.

Our watch/rating logs lack a recommendation request ID or click/referral source.
A later watch of a recommended title may be organic; temporal matching is an
approximation, not evidence that the recommendation caused the choice. We can
audit returned-list concentration, but cannot establish the feedback loop's
causal effect on viewing from this telemetry alone.

The assumptions need not hold equally across populations. Age restrictions
change eligible catalogs, users with histories have different exclusions, and
assigned experiments use different policies. We therefore separate serving
routes, retain model/version counts, exclude assigned experiments from the
target mitigation, and keep the existing age filter. We do not infer demographics
or treat unobserved movies as negative preference labels.

Our mitigation gives one eligible less-popular title a randomized opportunity at
rank 20 on non-experiment popularity requests, preserving ranks 1–19. Telemetry
records the replaced title and conditional selection probability. This reduces
dependence on historical popularity without pretending that random exposure is
proof of user preference. Before/post audits measure concentration, catalog
coverage, route mix, latency and licensing-price proxies; a paired unmodified
list measures the mechanical exposure change. Engagement, training benefits and
long-term loop reduction require longer observation and additional causal study.

References: [Chaney et al., algorithmic confounding](https://arxiv.org/abs/1710.11214)
and [Sculley et al., hidden feedback loops](https://papers.nips.cc/paper_files/paper/2015/file/86df7dcfd896fcaf2674f757a2463eba-Paper.pdf).
