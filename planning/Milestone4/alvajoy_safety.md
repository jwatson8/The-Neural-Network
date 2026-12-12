# Safety: age-appropriate recommendations

**Owner:** Alvajoy Asante

**Reviewer:** Frank Tsai

## Anticipating risks: Safety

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

## Owned analysis: Safety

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
minors would leave out minors whose ages are missing. No production
count or rate is established here.

The coverage gap limits our ability to classify users and measure
the filter's real-world reach. It does not mean that unknown-age
requests go unfiltered. They are treated as under 13 precisely
because the age is missing.

PR [#90](https://github.com/jwatson8/The-Neural-Network/pull/90),
merged December 9, backfilled user ages so that age-based analysis
and filtering have data to work with. The telemetry coverage
figures above still limit conclusions drawn from those records.

Behavioral evidence comes from
[`src/tests/test_age_filter.py`](../../src/tests/test_age_filter.py).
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
[`src/service/age_policy.py`](../../src/service/age_policy.py):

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

[`src/service/api.py`](../../src/service/api.py) applies the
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
title. No result from such a query is reported here.

The strict unknown-age default has a cost. An adult whose age is
missing receives only G and PG recommendations. A teen whose age
is missing also loses access to PG-13 recommendations. Both may
receive fewer eligible choices than their actual age permits.

Blocking unknown certifications can likewise exclude a title that
would be appropriate if its certification were known. These are
tradeoffs of favoring protection when age or certification data
is incomplete.

The requested experiment-flag tradeoff is not supported by the
checked-in control path: disabling experiment decisions does not
disable its age filter. A policy name by itself is not proof of
filtering, so future serving changes should preserve the filter
and be checked against the route-level tests.

### Future monitoring

Run a periodic query that counts R-rated recommendations served
to users known to be under 18. Alert if that count is above zero.
This is a proposed monitoring check, not a reported production
result or a claim that the alert already exists.

Review the count alongside age coverage. Missing age prevents the
query from identifying all minors, so the alert is a useful signal
for known minors rather than a complete safety guarantee. The
route-level tests remain necessary for checking the intended
unknown-age behavior.

## Incident response

The team incident postmortem belongs in the compiled report and is
owned by a teammate. Refer to that write-up when the compiled report
is available; this analysis does not duplicate the incident plan.
