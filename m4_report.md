# Anticipating Risks
## Fairness
### Process
To identify fairness requirements, we began by examining the potential harms associated with our recommendation service, the demographic attributes available to us, and the mechanisms through which user behavior could introduce biases into our serving architecture. We then considered competing definitions of fairness and evaluated their compatibility with our broader system goals. This process informed our decision to prioritize an empirical audit of gender-based disparities in recommendation quality.

## Protected Attributes
Although our information about users are relatively sparse, one bit of information we do have access to is gender. Gender is an optional category that users might include in their profiles, self-identifying as either male or female. Both our ML-svd model and our cold-start LLM-based approach ignore gender (gender is not a trainable element in either, which means at least for our ML-training pipeline we embrace a philosophy of anti-classification). This does not guarantee that our system is free from gender-based discrepancies.

### Possible Harm
One possible harm might be that our recommendation system might be weighted to preference movies that males enjoy more so than females enjoy, or vice versa. This is a harm of outcomes because it means that our service provides disproportionate and gendered outcomes to one gender over another.

### Bias Sources
There are multiple sources of where this bias might come from. This bias might operate at multiple levels in our system. Given that weightings are generated across two of our serving platforms (SVD, popularity fallback) from historic user watch events if our user base has a gender discrepancy (e.g., most of our users are male, or most of our users are female) or watch events are gendered (e.g., males watch more movies than women, or women watch more movies than men) if there are gender discrepancies in movie preferences that can infect the entire inference pipeline.

### Conflicting Fairness Goals
There are at least two types of fairness goals in conflict here.

- Equality: all people should be treated equally, regardless of their gender. The existing serving-pipeline can be said to prioritize this system because we do not make conscious decisions that prioritize men-or-women. The system learns from viewing events in the aggregate, and then fetches recommendations on those viewing events.

- Equity: all people should receive roughly equivalent outcomes, regardless of their gender. This approach *might* not describe our current system. If it turns out that there is a gender discrepancy in our current serving pipeline then one solution might be provide different serving pipelines between men and women. This would violate equal treatment (as well as a gender-blind philosophy of anti-classification), in the name of resolving disparate outcomes.

## System Goals
The relevant question here is whether or not it is appropriate to consider gender in our serving architecture. If there are disparate gendered outcomes, then it may make sense to do so. Why? Particularly because, as a business, we are interested in providing content that users want to watch. If it turns out that there are real gendered-differences in movie preferences, then accounting for the user's gender better aligns with our business goals and the user's experience. On the other hand, there is a risk for *representational harm* by contributing to stereotypes that "men like these movies" and "women like these movies." 

Broadly, if user experience improves, some-level of stereotyping can be permitted on the grounds that classification is *voluntary*. If a user does not agree with the classification they receive, then they can simply change their stated gender to embrace an alternative stream of movies. We might also allow users to "opt-out" of gender-informed recommendations (although the problem identifies that there may simply be no such thing as a "gender-neutral" option because we are gendered beings).

### Plausible Measure
To test this, we should perform an audit of our *male* and *female* viewers, and see to what extent our serving pipelines provides disparate outcomes to them.

Measurably, we should ask: among users with a known gender receiving popularity-based recommendations, women's mean precision@20 should be at least 95% of men's (a gap of at most 5%) measured over the same evaluation window for both groups with a 95% confidence interval.

This measurement connects to *equity* and attempts to reduce *disparate outcomes* particularly by focussing on parity in recommendation quality. It seeks to ensure that recommendations provided to men and women are approximately equally likely to be relevant.

### Possible Solutions
In addition to fixing the pipeline, one possible improvement could also involve monitoring.

*Continuous Fairness Monitoring*: We could periodically calculate subgroup performance metrics and alert developers when disparities exceed established thresholds. This would help detect emerging disparities caused by changes in user demographics, viewing behavior, or the movie catalog. If users add more demographic information about themselves, the monitoring environment could expand to consider other categories.

## Safety
### Process

The team used a safety drill to examine a plausible harm in the
recommendation service. We considered what could happen when the
service recommends movies without accounting for a user's age,
then identified a control at the point where movies are selected.

The service has three serving routes: `popularity_fallback`,
`llm_content`, and `collaborative_svd`. A safety control must apply
across all three routes, not just to one model or one route.

### Risk and mitigation

A minor could receive a recommendation for an R-rated movie. The
mitigation is an age-based certification filter in the serving
path. It blocks R-rated movies for all minors and uses the
under-13 rules when age is unknown.

## Security
The live cold-start worker previously interpolated upstream `self_description_likes` and `self_description_dislikes` into an LLM user message. The course User API is the trust boundary: preference text can contain instructions that compete with the extraction task. The worker stores generated positive and negative search phrases, which influence TF-IDF movie ranking. If an account holder can place arbitrary text in those fields, they could steer their recommendations. [Worker](src/service/profile_worker.py), [ranker](src/service/cold_start.py)

## Feedback Loops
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

# Owned Analysis and Mitigation
## Fairness - Gender Based Discrepancies 
- *Owner*: Nathan
- *Reviewer*: Alvajoy, review found [here](https://github.com/jwatson8/The-Neural-Network/pull/95)
- *Analysis artifacts*: [planning/Milestone4/analysis/gender_fairness](planning/Milestone4/analysis/gender_fairness)

### Initial Investigation and Results
Initial investigations into the problem were complicated by the fact that our system did not currently save user-information outside of their age. This required modifying the serving-pipeline to record user gender, as well as backfilling. The backfill changes can be [found here](https://github.com/jwatson8/The-Neural-Network/commit/1f6148d94304ba4d0ce21faf0069041e19da6b9b).

After backfilling user details, it was possible to analyze our system. Outside of the single-day framework detailed, we investigated the historical discrepancy between male and female recommendations. Initial data inspection took every serve from `2026-11-20` to `2026-12-01`. This window was chosen because every serve had a full 7-days of ratings ingested afterwards, and earlier dates had partial or missing ratings (12-01 was the date of our disk incident that complicated our system). For each serve (one top-20 list), a hit is a recommended movie the user rated 7–10 within 7 days after the serve; precision@20 = hits ÷ 20. Each user's serves were averaged first, then averaged across users within each gender.

We then averaged these differences across users in gender, and calculated the gender gap between our serving infrastructure. The audit query is [1_gender_audit.sql](planning/Milestone4/analysis/gender_fairness/1_gender_audit.sql).

#### Gender gap F minus M (percentage points ± 95% CI; * = CI excludes 0)*
| population | model | gap (F-m) | women P@20| Men P@20 | W / M |
| --- | --- | --- | --- | --- | --- |
| all users  | collaborative_svd   | 0.01 ± 0.75    | 7.04 | 7.03 | 1.00 |
| all users  | llm_content         | 0.09 ± 0.04 *  | 6.68 | 6.58 | 1.02 |
| all users  | popularity_fallback | -0.70 ± 0.06 * | 8.97 | 9.67 | 0.93 |
| adults 18+ | collaborative_svd   | 0.04 ± 0.76    | 7.07 | 7.04 | 1.00 |
| adults 18+ | llm_content         | 0.10 ± 0.04 *  | 6.68 | 6.58 | 1.02 |
| adults 18+ | popularity_fallback | -0.69 ± 0.06 * | 9.00 | 9.69 | 0.93 |

The results indicated that most of our models did not have a large gap, but that popularity_fallback did. Women scored worse than men on the critical metric which was precision.

- *Why?*: Popularity fallback uses most popular movies. Because our user-base was overwhelmingly male (83%), this means that "popularity" is broadly a gendered proxy for "popular for males." 
- Possible reason that the others *didn't* have a discrepancy: It's possible that even if discrepancies exist in the broader dataset, it is possible that in collaborative filtering users become "siloed" in their appropriate gendered orbits (our SVD pipeline still has low enrollment and low sample size CI about .75, so this should not be overstated), or in the LLM route are given movies more aligned to their idiosyncratic tastes. These are simply hypotheses, they are not based on sustained testing. More data and investigations would be needed to confirm or deny them.

Based on these findings, in addition to monitoring, I proposed adjusting the recommendations for popularity fallback to be gender-aware for women.

### A/B Experimentation and Results
My proposed mitigation sought to boost the likelihood that our popularity fallback would produce desirable recommendations for women. Because the popularity list was built mostly from men's activity, I considered for women we rerank its top 100 movies. A movie moves up based on how many of all women's 7+ ratings it received, which is a measure of what women both watch and like. This produced a possible [boost treatment](src/experimentation/data/women_popularity_boost.json) that could be used to improve the popularity of movies relative to women. The per-movie counts behind it were exported with [2_export_boost_counts.sql](planning/Milestone4/analysis/gender_fairness/2_export_boost_counts.sql), and the offline comparison of candidate boosts is in [offline_boost/compare.py](planning/Milestone4/analysis/gender_fairness/offline_boost/compare.py).

Rather than roll this change out to all users, we used the service's existing experimentation infrastructure to implement an A/B test that used this boost. We targeted **50%** of women in our user-base for the experiment, and put half in the control condition and half in the experimental condition. In effect, 1/4 of female users were given the experimental condition. Eligible users in the A/B test were **only women**, and the proposed experiment should have no effects on men using the platform because they are given the existing serving infrastructure. 

For women in the treatment/ experimental condition the change to serving, using the popularity boost file linked above, is as follows:
`score = popularity + 0.2 * ln(movie's share of all 7+ ratings given by women)`

Implementation of this treatment can be [found here](src/service/women_boost_treatment.py).

The experiment ran from `2026-12-10:10:00AM` to `2026-12-11:05:00PM`. A rating counted as a "hit" if it came any time after the serve and before the period ended. That's shorter than the audit's 7 days, so the absolute numbers are lower and only comparisons within the experiment are valid. Grouping was done by the user's assignment (treatment vs control) and only examined the popularity route. The results below come from [3_experiment_precision.sql](planning/Milestone4/analysis/gender_fairness/3_experiment_precision.sql):

#### precision@20 by group (% ± 95% CI)
| grp | users | serves | precision_at_20 |
| --- | --- | --- | --- |
| men                 | 201118 | 348449 | 2.33 ± 0.01 |
| women: control      |  10131 |  17593 | 2.22 ± 0.05 | 
| women: not enrolled |  20523 |  35362 | 2.23 ± 0.04 |
| women: treatment    |  10223 |  17725 | 2.20 ± 0.05 |


#### precision@20 comparisons (percentage points ± 95% CI; * = CI excludes 0; relative change in brackets)

| treatment_minus_control | control_minus_men | treatment_minus_men | share_of_gap_closed |
| --- | --- | --- | --- |
| -0.02 ± 0.07 (-  1%) | -0.11 ± 0.05 * (-  5%) | -0.13 ± 0.05 * (-  6%) | -14%


#### Fit: share of each user's 7-10 ratings in the period that the list recommended first
| grp | users | good_ratings | fit |
| --- | --- | --- | --- |     
| men                 | 119532 |       164030 | 74.79 ± 0.23 |
| women: control      |   5830 |         7952 | 73.76 ± 1.04 |
| women: not enrolled |  11857 |        16080 | 74.20 ± 0.72 |
| women: treatment    |   5971 |         8046 | 72.89 ± 1.04 |

| treatment_minus_control |  control_minus_men   |  treatment_minus_men |
| --- | --- | --- |  
| -0.87 ± 1.47 (-  1%) | -1.03 ± 1.07 (-  1%) | -1.90 ± 1.06 * (-  3%)|

Unfortunately, the experiment failed to demonstrate an improvement in recommendation quality for women. Although the treatment group had marginally lower Precision@20 than the control group, this difference was not statistically significant. Consequently, we cannot conclude that the intervention improved or worsened recommendation quality. 

Investigating why there didn't seem to be much of a difference, our investigation into popularity fallback found that the effect of the treatment mostly overlapped with the control list, and to the extent it offered new suggestions those movies were generally placed at the lower half of the list. The tables below come from [4_experiment_lists.sql](planning/Milestone4/analysis/gender_fairness/4_experiment_lists.sql).

#### Popularity lists differ between users only by already-seen and age-blocked movies.
|    arm    | serves | distinct_lists | pct_most_common_list |
| --- | --- | --- | --- |
| control   |  17593 |          11125 |                  1.1 |
| treatment |  17725 |          10963 |                  0.8 |


#### Movies whose exposure changed most (% of serves containing it, average position)
| movie_id | pct_control | pct_treatment | pos_control | pos_treatment |
| --- | --- | --- | --- | --- |
| m*a*s*h+1970                                          |         0.0 |          88.1 |        19.2 |          13.4 |
| thirty+two+short+films+about+glenn+gould+1993         |        31.8 |          96.1 |        17.0 |          11.3 |
| return+of+the+jedi+1983                               |        59.5 |           2.3 |        15.5 |          13.2 |
| misery+1990                                           |        15.7 |          65.8 |        17.8 |          15.3 |
| the+fugitive+1993                                     |        70.6 |          24.7 |        14.9 |          17.3 |
| saving+private+ryan+1998                              |        37.2 |           0.1 |        16.8 |          18.9 |
| the+lord+of+the+rings+the+two+towers+2002             |        76.6 |          43.0 |        14.4 |          16.5 |
| terminator+2+judgment+day+1991                        |        90.7 |          66.9 |        10.1 |          15.3 |
| fargo+1996                                            |        49.8 |          30.2 |        16.2 |          17.3 |
| the+sixth+sense+1999                                  |         3.6 |          20.1 |        16.6 |          17.3 |
| fight+club+1999                                       |        19.7 |           3.6 |        17.5 |          18.6 |
| sense+and+sensibility+1995                            |         1.4 |          16.9 |        11.3 |          16.6 | 
| the+empire+strikes+back+1980                          |        91.0 |          78.8 |        11.7 |          14.1 |
| american+beauty+1999                                  |        24.1 |          36.2 |        17.3 |          16.9 |
| the+lord+of+the+rings+the+return+of+the+king+2003     |        86.6 |          74.8 |        13.1 |          14.7 |
| toy+story+1995                                        |        45.2 |          56.8 |        15.0 |           7.7 |
| dances+with+wolves+1990                               |        12.2 |           0.8 |        17.3 |          16.6 |
| throne+of+blood+1957                                  |         0.0 |          11.1 |             |          18.0 |
| heathers+1988                                         |        86.4 |          95.3 |        13.7 |          10.5 |
| the+lord+of+the+rings+the+fellowship+of+the+ring+2001 |        64.8 |          56.7 |        15.3 |          15.7 | 
| die+hard+with+a+vengeance+1995                        |         7.6 |           0.0 |        18.1 |               |
| the+princess+bride+1987                               |         1.6 |           9.2 |        11.8 |          16.4 |
| ed+wood+1994                                          |        45.6 |          51.4 |        16.5 |          16.2 |
| taxi+driver+1976                                      |         5.7 |           0.0 |        18.3 |          19.9 |
| one+flew+over+the+cuckoos+nest+1975                   |         0.1 |           5.3 |        19.4 |          18.5 |

It is possible that the treatment might work over a greater measurement period (i.e., extending the window to a week instead of a day), but at least for the stated measurement the treatment fails and based on the available evidence, we would not recommend deploying this intervention to the broader user population. Future interventions might normalize the lift by measuring how disproportionately popular a movie is among women relative to the overall population i.e. 
` Lift = P( m | female positive rating) / P (m | Positive rating)`, although offline tests for this data didn't seem super promising. Another approach might be stronger smoothing, e.g., add pseudo-ratings at the average rate, or only boost movies with at least N ratings from women, so that a few enthusiastic ratings can't push a niche film like Thirty Two Short Films About Glenn Gould into 96% of lists.

 ### Monitoring Infrastructure
While we think about future improvements, we have added a monitoring infrastructure.

The monitoring infrastructure [adds new columns](src/database/migrations/add_monitoring_schema.sql) and a [calculation](src/monitoring/calculations/gender_fairness.py) to the monitoring worker's [workload](src/monitoring/workload.py). Every five minutes, the worker [counts](src/database/interactions/gender_fairness_counts.py) the popularity fallback serves and hits for women and men, scoring the serves made 24 hours earlier so that every serve has had a full day to collect ratings (a hit is a recommended movie rated 7+ within those 24 hours). Only the production `popularity_fallback` route is scored.

It also includes a [new Grafana dashboard](src/monitoring/grafana/dashboards/gender-fairness.json) that graphs the rolling 24-hour precision@20 for women and men, and the relative gap between them (|women − men| ÷ the higher precision@20). The [alert configuration](src/monitoring/grafana/provisioning/alerting/quality-cost-rules.yaml) sends a critical alert to our Discord if that gap stays above 15% for one hour, with at least 1,000 serves per gender. Our 5% fairness requirement is drawn as a line on the graph, a visual indicator of when we are not in compliance, with no alert. This design decision accounts for the fact that we already know the current infrastructure is not in compliance: alerting at 5% would fire constantly, so the alert is reserved for a gap that is getting substantially worse.

Tests for the counts, persistence, alert and dashboard are in [test_gender_fairness.py](src/monitoring/tests/test_gender_fairness.py).

Photos of new dashboard here.
![Gender gap panel](planning/Milestone4/analysis/gender_fairness/screenshot-genderGap.png)
![Precision@20 by gender panel](planning/Milestone4/analysis/gender_fairness/screenshot-PrecisionCompare.png)

## Security - LLM Injection
**Owner**: Frank
**Reviewer**: Jace [(PR here)](https://github.com/jwatson8/The-Neural-Network/pull/93)
### Analysis / Evidence

The baseline accepted unexpected output keys and oversized strings. A scripted unrelated profile changed the top-ranked movie, demonstrating the application-level integrity impact of accepting misleading search phrases. [Evaluation](planning/cold_start_security_evaluation.md)

### Mitigation

The worker validates lookup records, caps successful HTTP bodies at 64 KiB and each input field at 2,000 characters, and preserves multilingual and multiline text. It sends preferences as JSON data and places trusted extraction instructions in the system message. Output must contain exactly two strings, each at most 512 characters. Invalid content closes the job without replacing an existing profile. Eligible users without a profile receive popularity fallback. The bounded-read regression covers a response that ends before its declared length. Incomplete declared-length and chunked responses remain retryable, as do timeouts. A model response cut off by the token limit on the first claim gets one retry. [Worker](src/service/profile_worker.py)

### Evaluation / Results

The 17-case paired offline matrix used synthetic inputs and scripted LLM responses.

| Outcome | Before | After |
|---|---:|---:|
| Invalid-content jobs completed without saving a profile | 0/9 | 9/9 |
| Model stub calls | 13 | 10 |
| Nonempty saved profiles | 9 | 4 |
| Pending retries after the first attempt | 6 | 3 |
| Benign cases with expected top recommendation | 3/3 | 3/3 |

The regression run passed 144 tests and 95 subtests with zero failures or skips. [Tests](src/tests/test_profile_worker_security.py)

### Limitations / Residual Risk

Real-model susceptibility and changes in attack success rate remain unmeasured. A structurally valid but semantically manipulated profile can still influence recommendations. The scripted case promoted the target to rank 1 both before and after mitigation.

## Safety: Minors and R-Movies
**Owner**: Alvajoy. **Reviewer**: Frank [PR here](https://github.com/jwatson8/The-Neural-Network/pull/98)
### Analysis and evidence

The safety question is whether a recommendation list can contain
an R-rated title when the recipient is under 18. The concern is
about the movies returned by the recommender, not proof that a
user watched any of them.

Age data is needed to measure this issue by user group. In the
telemetry, age is known for only about 17,706 of 1,000,000 records.
Most records therefore cannot be classified by age. Among users
with known age, about 42.8% are under 13.

The known-age group should not be assumed to represent everyone
in the telemetry. The under-13 share describes users with known
age, not all users. Missing ages also mean that an analysis
restricted to known minors cannot account for every minor.

This is the key negative result: production telemetry alone cannot
confirm that zero R-rated titles reached minors. A count for known
minors would leave out minors whose ages are missing. See analysis in incident report for more details.

The coverage gap limits our ability to classify users and measure
the filter's real-world reach. It does not mean that unknown-age
requests go unfiltered. They are treated as under 13 precisely
because the age is missing.

PR [#90](https://github.com/jwatson8/The-Neural-Network/pull/90),
merged December 9, backfilled user ages so that age-based analysis
and filtering have data to work with. The telemetry coverage
figures above still limit conclusions drawn from those records.

Behavioral evidence comes from
[`src/tests/test_age_filter.py`](src/tests/test_age_filter.py).
The route tests check that under-18 users receive no R-rated movies
through `popularity_fallback`, `llm_content`, or
`collaborative_svd`. They also check the strict default for unknown
age and age-lookup failures.

The tests cover the age boundaries and confirm that adults can
receive R-rated movies. This distinguishes the minor protection
from a blanket restriction on the catalog.

These tests verify the implemented behavior in the tested cases.
They do not measure production exposure or establish that every
production request followed the same path. Test results and
telemetry address different parts of the safety question.

### Implemented mitigation

The mitigation is implemented and deployed. The policy is in
[`src/service/age_policy.py`](src/service/age_policy.py):

| User age | Allowed certifications |
| --- | --- |
| Under 13 | G and PG |
| 13 to 17 | G, PG, and PG-13 |
| 18 and over | Unrestricted |
| Unknown | G and PG, as for under 13 |

R-rated movies are blocked for every minor. Movies with unknown,
missing, or unrecognized certifications are also blocked for
minors. This prevents a missing certification from being treated
as evidence that a title is suitable.

Blocked movies have their scores set to `-inf` before selection.
This keeps them out of the selected recommendation list rather
than merely lowering their rank.

[`src/service/api.py`](src/service/api.py) applies the
certification filter in the serving path for all three routes.
The default control serving policy is named
`legacy+age_filter_v1`. In the checked-in code, `age_filter_v1` is
part of that policy name, not a separate on/off experiment flag.
The control path applies the filter even when experiment decisions
are disabled.

### Post-deployment check and tradeoffs

The route-level tests are the available behavioral check for the
filter. They cover the three routes and exercise the conservative
handling of unknown age and lookup failure. Their results support
the policy behavior without requiring an invented production count.

A production check can query recommendations for R-rated titles
served to users known to be under 18. The result would cover only
the known-age portion of telemetry. A zero count in that subset
would not prove that no minor with missing age received an R-rated
title.

The strict unknown-age default has a cost. An adult whose age is
missing receives only G and PG recommendations. A teen whose age
is missing also loses access to PG-13 recommendations. Both may
receive fewer eligible choices than their actual age permits.

Blocking unknown certifications can likewise exclude a title that
would be appropriate if its certification were known. These are
tradeoffs of favoring protection when age or certification data
is incomplete.

More detail on this and our team's response to it can be found in incident report.

### Future proposals

Future monitoring proposals could run a periodic query that counts R-rated recommendations served
to users known to be under 18 and alert if that count is above zero. We could then review the count alongside age coverage. Missing age prevents the query from identifying all minors, so the alert is a useful signal
for known minors rather than a complete safety guarantee. This suggestion might be redundant with existing implimentation. 

Another non-model control could also include a certain level of assurance/control for users attempting to create an account such as requiring a photo-id or a credit-card to use our service. These assurances would help ensure age compliance beyond our monitoring proposals and service fix.

## Feedback Loops - Breaking the Cycle
**Owner:** Jace Watson. **Reviewer:** Nathan (`cheepsahoy`), [review comment on PR #96](https://github.com/jwatson8/The-Neural-Network/pull/96#discussion_r4896222618).

We traced the popularity → recommendation → observed interaction → retraining cycle using the world-versus-machine process in [the breadth analysis](planning/Milestone4/feedback_loop_risks.md). The baseline's SVD routes handled only approximately 0.10% of responses; popularity routes handled approximately 41.68%, including experiment variants. Low SVD enrollment is a separate coverage problem. Popularity exposure can remain concentrated without SVD serving many users.

**Fundamental attribution limitation.** Watch/rating events lack recommendation request, clicked-rank and referral IDs. A later watch of a recommended movie may be organic. The existing [rating-attribution helper](https://github.com/jwatson8/The-Neural-Network/blob/422f3da8b9343177c709f716f0aa37a9f2dba219/src/database/interactions/rating_attributions.py) matches user/movie/time, with a repository default of 24 hours; this approximation does not identify viewing caused by our recommendation. We cannot demonstrate improved preference, changed viewing behavior, or elimination of a long-term feedback loop from these records. Closing this gap requires client rendering/click/playback-source events linked to request ID, movie and rank, plus a suitable causal design. Server logs alone cannot supply that missing client evidence.

**Analysis.** Our observable unit is a movie slot in a server-recorded response, not confirmed client rendering or viewing. All positions count equally. The [audit](https://github.com/jwatson8/The-Neural-Network/blob/422f3da8b9343177c709f716f0aa37a9f2dba219/src/feedback_loops/audit.py) samples at most 20,000 responses by deterministic MD5 ordering of request UUIDs within fixed UTC windows. It exports aggregates, not user-level records. A frozen model artifact (`c95e287c…`) defines the 2,569-title catalog and top 20% popularity head. Metrics are exposure HHI (`sum(title share²)`), the 20 most-exposed titles' slot share, reference-tail share and catalog coverage. Coverage uses the full catalog; individual age-eligible catalogs can be smaller.

The [baseline run](https://github.com/jwatson8/The-Neural-Network/actions/runs/48915800366) covers December 11 01:57:42–December 12 01:57:42 UTC: 745,663 responses, 20,000 sampled, and 7,690 target popularity lists. Those lists exposed 78 titles, gave 71.02% of slots to 20 titles, and gave none to the reference tail. This demonstrates concentration, not causal amplification through retraining.

**Mitigation and deployment.** The [policy](https://github.com/jwatson8/The-Neural-Network/blob/422f3da8b9343177c709f716f0aa37a9f2dba219/src/service/feedback_exploration.py) keeps ranks 1–19 and uniformly chooses one unseen, age-eligible title outside the popularity head for rank 20. This chosen 5% slot budget is not a learned optimum. Assigned experiments, SVD/content rankings, short lists and empty candidate pools are preserved. Both trained and live histories are excluded. No A/B experiment is required. Nullable `recommendation_serves.feedback_metadata` records application/skip reason, age bracket, original/replacement title, pool size and conditional slot probability; that probability is not a full-list propensity.

[Production deployment](https://github.com/jwatson8/The-Neural-Network/actions/runs/48917723905) completed December 12 at 02:16:30 UTC with code `422f3da`. Linux CI passed 800 tests; Docker verified migration, serving, audit and model switching. The active model remained `daily-2026-12-07`; this change modifies serving policy, not trained weights.

**Post-deployment assessment.** The [manual audit](https://github.com/jwatson8/The-Neural-Network/actions/runs/48918870016) covers 02:16:31–02:23:31 UTC, seven minutes: 4,096 recorded responses and 1,528 eligible popularity lists. All 1,528 recorded `tail_slot`, with no policy errors. Using the largest shared equal-request checkpoint gives:

| Metric, 1,000 popularity requests per window | Before | After |
| --- | ---: | ---: |
| Exposure HHI (lower is less concentrated) | 0.03065 | 0.02866 |
| Top-20 title slot share | 71.13% | 69.11% |
| Reference-tail slot share | 0% | 5% |
| Catalog titles / coverage | 76 / 2.96% | 867 / 33.75% |

A [paired reconstruction](https://github.com/jwatson8/The-Neural-Network/blob/422f3da8b9343177c709f716f0aa37a9f2dba219/src/feedback_loops/compare.py) puts each original rank-20 movie back. On the same 1,528 requests, unchanged lists would contain 74 titles versus 1,173 actually returned; top-20 share falls from 70.94% to 68.50%. This isolates mechanical list changes, not unobserved user responses.

Recorded p95 serving duration was 40.34ms before and 37.67ms after; neither cohort contained a sampled duration ≥600ms. Mean known recommended-title license price was 0.34988 versus 0.33912, a price proxy, not spending or demonstrated savings. Traffic/load differences prevent attributing latency changes to the policy. Post-window charge data had not arrived: the latest charge was 00:25:18 UTC. Zero retrieved charges does not mean zero viewing or cost.

The trade-offs are possible relevance loss at one low-ranked slot and extra provenance storage. Concentration remains high. The short window, mostly-adult post cohort (1,513/1,528), missing pre-rollout age snapshots and imperfect assignment proxy limit generalization. Before/after differences are observational. Exposure improvement does not establish engagement, better retraining, higher SVD coverage or a broken long-term loop.

The [audit workflow](https://github.com/jwatson8/The-Neural-Network/blob/422f3da8b9343177c709f716f0aa37a9f2dba219/.github/workflows/feedback-audit.yml) runs every six hours and manually at any time. It warns on concentration (≥100 target requests; top-20 share ≥50%), policy errors and sampled ≥600ms responses. The concentration warning remains active. [Rollout/rollback instructions](deployment/FEEDBACK_LOOPS.md) and [aggregate evidence](planning/Milestone4/analysis/feedback_loops) support reproduction; rollback disables `FEEDBACK_EXPLORATION_ENABLED` and recreates the API.

# Incident Response
## Initial Response
Upon learning about the incident, our team was assembled the following evening (due to work-issues).

As per our assignment responsibilities, Nathan checked logging to verify the veracity of the claim.

To our dismay, it was impossible to initially verify whether or not the claim was true. This was due to two problems. 
- First, we did not record movie rating in our database when handing out recommendations.
- Second, we did not record user ages (or anything about users for that matter).
The combination of these facts made it both impossible to verify if the safety issue was true, but also impossible to satisfy the safety requirement even under an unduly cautious approach (e.g., just give everyone G/PG movies - this was impossible because we lacked movie rating).

When the team was able to be assembled, we sat on a call until we were confident that our approach was effective.
## Necessary Code Changes and Work Allocation
Work was assigned as follows:
- **Prepare serving Architecture for Fix (Alvajoy)**: Alvajoy handled the responding logic. His approach built a fail-safe system that refused to serve R-rated films for users whose age was not 18 or older, and PG-13 for users under 13. If a user did not have an age or age was null, they are automatically given the child-path. See Implementation [found here](https://github.com/jwatson8/The-Neural-Network/pull/86).
- **Backfill Movie Certification (Jace)**: Jace handled our movie backfill. He prepared a one-time service worker that probed the server API to fill our backlog. See implementation [found here](https://github.com/jwatson8/The-Neural-Network/pull/87)
- **User Age Backfill (Frank and Nathan)**: Frank and Nathan worked cooperatively to handle the user backfill. Frank implemented the [initial code](https://github.com/jwatson8/The-Neural-Network/pull/88) and Nathan a [follow-up](https://github.com/jwatson8/The-Neural-Network/pull/89).

The architecture would resolve the dilemma, but it was necessary to see through logging if the problem was solved. 

## Investigation and Logging
### Implementation
All investigation scripts, their raw output and a runbook are in [planning/Milestone4/incidentResponse](planning/Milestone4/incidentResponse). Both scripts are read-only: every statement against a real table is a `SELECT`, and the audit's scratch tables are temporary and dropped when the session ends, so they were safe to run against the live database.
- **Exposure audit:** [1_minor_exposure_audit.sql](planning/Milestone4/incidentResponse/1_minor_exposure_audit.sql) joins under-13 users to every movie in their `recommendation_serves` rows, using the new `movies.us_certification` column, and then to `user_movie_history`. It reports what we served them by rating, route and day, and which of those movies they then watched. See the [output from 2026-12-04](planning/Milestone4/incidentResponse/results/1_minor_exposure_audit_2026-12-04.txt); user IDs in the sample rows are masked.
- **Filter verification:** [2_hourly_filter_check.sql](planning/Milestone4/incidentResponse/2_hourly_filter_check.sql) counts under-13 requests per hour and how many contained a movie above PG. See the [output from 2026-12-04](planning/Milestone4/incidentResponse/results/2_hourly_filter_check_2026-12-04.txt).
- **Serve records:** the audit was possible only because every `/recommend` response was already stored in `recommendation_serves`, with its user, timestamp, route and list of 20 movies ([recommendation_serves.py](src/database/interactions/recommendation_serves.py)). The certification and age backfills let us score that history after the fact.
- **Backfills:** the full user backfill on 2026-12-03 wrote 946,863 ages, with 0 missing, and skipped 7,777 junk IDs (log kept on the VM). How to run it is in [USER_AGE_BACKFILL.md](deployment/USER_AGE_BACKFILL.md), and the movie backfill is in [MOVIE_CERTIFICATIONS.md](deployment/MOVIE_CERTIFICATIONS.md).
- **New serving logs:** every request now logs `age_source`, `age_bracket` and `age_lookup_ms` ([api.py](src/service/api.py)). Failed age lookups log `user_age_lookup_failed` ([user_lookup.py](src/service/user_lookup.py)), and failed certification refreshes log `certification_refresh_failed` ([age_policy.py](src/service/age_policy.py)). The behavior is covered by [test_age_filter.py](src/tests/test_age_filter.py).

### Data at Glance
For detailed investigation scripts, see the above implementation section. This section details, at a glance, the veracity of the accusation.
- 5,880 of the 5,994 under-13 users (98%) got at least one movie that isn't G or PG. That's 90,956 of their 94,518 requests (96%).
- About 860k of the roughly 1.89M movies recommended to them (45%) were R.
- 130 kids were shown NC-17 movies. 
- 4,562 under-13 users watched an R movie that we had recommended to them: 13,353 user-movie pairs. 16 users did the same with an NC-17 movie, and 2,953 with a PG-13 movie.
- Of all the R movies under-13 users watched, 13,354 of 19,384 (69%) were ones we had recommended to that user.
 
 One possible exonerating limitation is that every overlap counts as "watched after we served it". That's because we don't recommend movies the user has already watched. So the timing is believable, but it still doesn't prove our recommendation caused the watch: kids may well find Shawshank on their own.

 Realistically, however, the accusations were credible. Meaning our service's fix was desperately needed.
 
### Verifying our Filter
The age filter is working. It took effect during the 06:00 UTC hour on Dec 3, and no under-13 user has been served a restricted movie since.
- **Before:** almost every under-13 request had something above PG in it, about 200–270 an hour.
- **Changeover (06:00–07:00 UTC)**: 24 of 147 requests still had one. That fits the deploy landing partway through the hour, about an hour after PR #86 merged at 05:09 UTC.
- **After**: zero, from 07:00 UTC on Dec 3 through 00:25 UTC Dec 4. Under-13 requests kept coming in at normal levels the whole time (118–274 an hour), so the zeros mean the filter is blocking those movies, not that kids stopped using the service.

## Update to Incident Response
Our experience with the incident told us a few things.
- **More data**: Data is everything. Because we didn't store user age, it made evaluating this claim impossible at first. Our lesson has taught us that data that might not immediately be thought as relevant should be kept. Keeping too much data is relatively cost-free, catching-up can cost time. At the time we didn't think to store user age or movie rating despite the API having these elements. The decision to exclude that is unjustified based on our datastream. This repeats the course's insights about data-cascades in a smaller way: reckless design decisions created compounding problems later. 
- **An 'incident' isn't just service**: Our ML infrastructure didn't *fail*. When we designed monitoring, and our initial incident response, we thought only in terms of technical outages. But our system worked exactly as coded, and that meant minors were shown R-rated and NC-17 movies. Coding isn't just about the up-time of the service. It's also about the real-world consequences of that service, something that a HAZOP or FMEA analysis might have helped us catch earlier. In practice, some manner of user feedback (perhaps as part of the Kafka pipeline) could have stopped us early.

In light of these realizations, we've modified our incident response plan to include new responsibilities relating to fairness, security, feedback loops, and safety. [See our changes here](planning/Milestone4/incidentResponse/modified_incident_response_plan.md).