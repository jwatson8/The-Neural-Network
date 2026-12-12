# Feedback-loop risks: team breadth analysis

**Owner:** Jace Watson. **Reviewer:** Nathan (`cheepsahoy`), [PR #96 review](https://github.com/jwatson8/The-Neural-Network/pull/96#discussion_r4896222618).

We used the world-versus-machine framework: trace recommendations back to future training inputs, identify assumptions at each boundary, and connect each risk to telemetry and a mitigation. This table records the process.

| Boundary | Assumption and possible failure | Artifact inspected |
| --- | --- | --- |
| Ranking → user choice | Ranking reflects preference, but visibility also drives choice | Ordered response lists, route/model counts |
| Choice → telemetry | Watches indicate taste, but can be organic or exposure-dependent; missing watches are not dislike | Interaction/charge schemas, attribution helper, ingestion freshness |
| Telemetry → learning | Observed user/movie pairs represent preferences, but unexposed titles remain sparse | `recommender.fit`, training snapshots |
| Refit → ranking | Scores improve preference estimates, but popularity fallback and the content popularity term reuse selectively observed data | Frozen popularity head, exposure concentration, model provenance |

```mermaid
flowchart LR
  A[Popular movies ranked] --> B[More viewing opportunity]
  B --> C[Observed interactions]
  C --> D[Refit popularity / SVD]
  D --> A
```

The plausible harm is reduced discovery: repeatedly exposed titles collect evidence while other titles have little opportunity to demonstrate relevance. The mechanism can operate through fallback/content ranking even when SVD serves few requests. A stationary model's concentrated outputs alone do not establish repeated training-driven amplification.

**Attribution limit:** watch/rating events lack recommendation request, click and referral IDs. A later watch of a recommended movie may be organic. Temporal matching is an approximation, so these records cannot establish recommendation-caused viewing or prove that a mitigation breaks the long-term feedback loop. The observable audit outcome is the distribution of recorded returned lists, not confirmed client rendering or engagement.

Age eligibility, viewing histories and experiments change users' available movies. We therefore preserve age/history exclusions, separate routes/model versions and exclude assigned experiments from our mitigation. We do not infer demographics or label unexposed movies as disliked.

The implemented mitigation retains ranks 1–19 and gives one unseen, age-eligible movie outside the popularity head a uniformly selected opportunity at rank 20 on normal popularity requests. It requires no A/B experiment. Logging the original/replacement movie supports a paired exposure comparison. Before/post audits measure concentration, equal-sample catalog coverage, tail share, latency and licensing-price proxies. This reduces reliance on popularity at one slot; preference, viewing and training benefits remain unproven. Client source-link telemetry and a suitable causal design would be needed to investigate those effects.

References: [Chaney et al., algorithmic confounding](https://arxiv.org/abs/1710.11214); [Sculley et al., hidden feedback loops](https://papers.nips.cc/paper_files/paper/2015/file/86df7dcfd896fcaf2674f757a2463eba-Paper.pdf).
