# Anticipating Risks
## Fairness - Gender
### Process
To identify fairness requirements, we began by examining the potential harms associated with our recommendation service, the demographic attributes available to us, and the mechanisms through which user behavior could introduce biases into our serving architecture. We then considered competing definitions of fairness and evaluated their compatibility with our broader system goals. This process informed our decision to prioritize an empirical audit of gender-based disparities in recommendation quality.

## Protected Attributes
Although our information about users are relatively sparse, one bit of information we do have access to is gender. Gender is an optional category that user's might include in their profiles, self-identifying as either male or female. Both our ML-svd model and our cold-start LLM-absed approach ignores gender (gender is not a trainable element in either, which means at least for our ML-training pipeline we embrace a philisophy of anti-classification). This does not guarantee that our system is free from gender-based discrepancies.

### Possible Harm
One possible harm might be that our reccomendation system might be weigted to preference movies that males enjoy moreso than females enjoy, or vice versa. This is a harm of outcomes because it means that our service provides disproportionate and gendered outcomes to one gender over another.

### Bias Sources
There are multiple sources of where this bias might come from. This bias might operate at mulitple levels in our system. Given that weightings are generated accross all our serving platforms (SVD, popularity fallback, LLM-coldstart) from user watch events if our user base has a gender discrepancy (e.g., most of our users are male, or most of our users are female) or watch events are gendered (e.g., males watch more movies than women, or women watch more movies than men) if there are gender discrepancies in movie preferences that fan infect the entire inference pipeline.

### Conflicting Fairness Goals
There are at least two types of fairness goals in conflict here.

- Equality: all people should be treated equally, regardless of their gender. The existing serving-pipeline can be said to prioritize this system because we do not make concious decisions that prioritize men-or-women. The system learns from viewing events in the aggregate, and then fetches reccomendations on those viewing events.

- Equity: all people should recieve roughly equivlent outcomes, regardless of their gender. This approach *might* not describe our current system. If it turns out that there is a gender discrepancy in our current serving pipeline then one solution might be provide different serving pipelines between men and women. This would violate equal treatment (as well as a gender-blind philosophy of anti-classification), in the name of resolving disparate outcomes.

## System Goals
The relevent question here is whether or not it is appropriate to consider gender in our serving architecture. If there are disparate gendered outcomes, then it may make sense to do so. Why? Particularly because, as a business, we are interested in providing content that users want to watch. If it turns out that there are real gendered-differences in movie preferences, then accounting for the user's gender better alligns with our business goals and the user's experience. On the other hand, there is a risk for *representaitonal harm* by contributing to stereotypes that "men like these movies" and "women like these movies." 

Broadly, if user experience improves, some-level of stereotyping can be permitted on the grounds that classification is *voluntary*. If a user does not agree with the classification they recieve, then they can simply change their stated gender to embrace an alternative stream of movies. We might also allow users to "opt-out" of gender-informed reccomendations (although the problem identifies that there may simply be no such thing as a "gender-neutral" option because we are gendered beings).

### Plausible Measure
To test this, we should perform an audit of our *male* and *female* viewers, and see to what extent our serving pipelines provides disparate outcomes to them.

Measurably, we should ask: among users with a known gender receiving popularity-based recommendations, the absolute difference in Precision@20 between men and women should not exceed 0.5 percentage points over a rolling, single day evaluation window, provided both demographic groups have sufficient evaluation samples.

This measurement connects to *equity* and attempts to reduce *disparate outcomes* particularly by focussing on parity in reccomendation quality. It seeks to ensure that recommendations provided to men and women are approximately equally likely to be relevant.

### Possible Sollutions
In addition to fixing the pipeline, one possible improvement could also involve monitoring.

*Continuous Fairness Monitoring*: We could periodically calculate subgroup performance metrics and alert developers when disparities exceed established thresholds. This would help detect emerging disparities caused by changes in user demographics, viewing behavior, or the movie catalog. If users add more demographic information about themselves, the monitoring environment could expand to consider other categories.

# Owned Analysis and Mitigation
## Fairness - Gender Based Discrepancies 
- *Owner*: Nathan
- *Reviewer*: Alvajoy

*need to link PR where you comment or say something*
### Initial Investigation and Results
Initial investigations into the problem were complciated by the fact that our system did not currently save user-information outside of their age. This required modifying the serving-pipeline to record user gender, as well as backfilling. The backfill changes can be [found here](https://github.com/jwatson8/The-Neural-Network/commit/1f6148d94304ba4d0ce21faf0069041e19da6b9b).

After backfilling user details, it was possible to analyze our system. Outside of the single-day framework detailed, we investigated the historical discrepancy between male and female reccomendations. Initial data inspection took severy serve from `2026-11-20` to `2026-12-01`. This window was chosen because every serve had a full 7-days of ratings ingested afterwards, and earlier dates had partial or missing ratings (12-01 was the date of our disk incident that complicated our system). For each serve, we calculated the ratings users made, connected those to watch-events in the window, and checked to see if those movies were reccomended to the user by our serving infrastructure. Positive hits were considered if the movie recieved a 7-10 rating, negative hits if the movie recieved 1-6. 

We then averaged these differences accross users in gender, and calculated the gender gap between our serving infrastructure.

*Gender gap F minus M (percentage points ± 95% CI; * = CI excludes 0)*
| population | model |precision_gap|
| --- | --- | --- |
|all users  | collaborative_svd   | 0.01 ± 0.75    |
|all users  | llm_content         | 0.09 ± 0.04 *  |
| all users  | popularity_fallback | -0.70 ± 0.06 * |
| adults 18+ | collaborative_svd   | 0.04 ± 0.76    |
|adults 18+ | llm_content         | 0.10 ± 0.04 *  |
 adults 18+ | popularity_fallback | -0.69 ± 0.06 * |

The results indicated that most of our models did not have a large gap, but that popularity_fallback did. Women scored worse than men on the critical metric which was precision.
- *Why?*: Popularity fallback uses most popular movies. Because our user-base is overwhelmingly male, the most popular movies are the ones that men watch. This means that "popularity" is broadly a gendered proxy for "popular for males."
- Possible reason that the other's *didn't* have a discpreancy: Even if discpreancies exist in the broader dataset, because our other systems uses collaborative filtering users likely become "silod" in their appropriate gendered orbits, or are given movies more aligned to their idiosyncratic tastes.

Based on these findings, in addition to monitoring, I proposed adjusting the recommendations for popularity fallback to be gender-aware for women.

### A/B Experimentation and Results
My proposed mitigation sought to boost the likelihood that our popoularity fallback would produce desireable reccomendations for women. Because the popularity list was built mostly from men's activity, I considered for for women we rerank its top 100 movies. A movie moves up based on how many of all women's 7+ ratings it received, which is a measure of what women both watch and like. This produced a possible [boost treatment](https://github.com/jwatson8/The-Neural-Network/blob/main/src/experimentation/data/women_popularity_boost.json) that could be used to improve the popularity of movies relative to women.

Rather than roll-this change out to all users, we used the service's existing experimentation infrastructure to implement an A/B test that used this boost. We targeted **50%** of our user-base for the experiment, and put half in the control condition and half in the experimental condition. In effect, 1/4 of female users were given the experimental condition. Eligible users in the A/B test were **only women**, and the proposed experiment should have minimal effects on men using the platform because they are given the existing serving infrastructure. 

For women in the treatment/ experimental condition the change to serving, using the popularity boost file linked above, is as follows:
`score = popularity + 0.2 * ln(movie's share of all 7+ ratings given by women)`

Implementation of this treatment can be [found here](https://github.com/jwatson8/The-Neural-Network/blob/main/src/service/women_boost_treatment.py).

The results of the experiment or as follows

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

It is possible that the treatment might work over a greater measurement period (i.e., extending the window to a week instead of a day), but at least for the stated measurement the treatment fails and based on the available evidence, we would not recommend deploying this intervention to the broader user population. One strange finding is that despite these failures, both the control, treatment, and non-experiemntal serving condition met our proposed margin of error of .05 percentage points indicating that no experiment was needed at all.

Future interventions might apply a higher weight, or attempt to find more niche films that women enjoy albeit ones with fewer ratings that don't rank as high. Another might normalize the lift by measuring how disproportionately popular a movie is among women relative to the overall population i.e. 
` Lift = P( m | female positive rating) / P (m | Positive rating)`

 ### Monitoring Infrastructure

While we think about future improvements, we have added a monitoring infrastructure 
# Incident Response
