# Safety: age-appropriate recommendations

**Owner:** Alvajoy Asante

**Reviewer:** Frank Tsai

## Issue and telemetry analysis

The recommender could recommend an R-rated movie to a minor. The team used this
case in its safety drill.

Age is known for only about 17,706 of 1,000,000 telemetry records, and a large
share of users with known age are under 13. This is a negative result for the
analysis: most records cannot be assigned to an age group, and the known-age
group cannot be assumed to represent the whole population. The coverage gap
limits what the telemetry can tell us about exposure of minors to R-rated movies. A production
count or rate of such recommendations is [TODO], not established by these data.

PR [#90](https://github.com/jwatson8/The-Neural-Network/pull/90), merged
December 9, backfilled user ages to support age-based analysis and filtering.
The remaining telemetry coverage gap is why unknown ages receive the strictest
filter.

## Mitigation

The age filter is implemented on main in
[`src/service/age_policy.py`](../../src/service/age_policy.py). Children under
13 may receive only G and PG movies. Users aged 13 to 17 may also receive PG-13
movies. Adults are unrestricted. R-rated movies are blocked for all minors.
Unknown age is treated as under 13. Movies with missing, unknown, or
unrecognized certifications are blocked for minors.

[`src/service/api.py`](../../src/service/api.py) applies the filter in the
serving path for `popularity_fallback`, `llm_content`, and `collaborative_svd`.
The default control serving policy is named `legacy+age_filter_v1`;
`age_filter_v1` identifies the policy rather than a separate feature flag.
Production deployment version and time: [TODO].

## Post-deployment effectiveness and tradeoffs

[`src/tests/test_age_filter.py`](../../src/tests/test_age_filter.py) verifies
that under-18 users do not receive R-rated movies across the three serving
routes. It also checks the strict default for unknown ages and age-lookup
failures. These route-level tests verify the implemented behavior, but they are
not a production telemetry measurement. Full production confirmation is limited
by the low age coverage described above. Production effectiveness measurement:
[TODO].

The strict default protects users whose ages are unknown, but it can over-filter
adults and teens whose ages are simply missing. Blocking unknown certifications
can also exclude movies that would otherwise be age-appropriate.

## Anticipating risks: Safety

**Process:** Use the safety drill to identify a plausible harm and a serving
control. **Risk:** The recommender could suggest an R-rated movie to a minor.
**Mitigation:** Apply the age-based certification filter on all three serving
routes, treating unknown ages as under 13.
