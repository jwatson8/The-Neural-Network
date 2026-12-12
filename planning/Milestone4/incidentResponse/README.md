# Incident response: restricted movies recommended to underage users

We got a complaint that underage users were being recommended R-rated movies. This
folder holds the read-only SQL we used to measure how many minors were affected and
to confirm that the fix worked, along with the output of each script from the VM.

## Summary

| | |
| --- | --- |
| **Problem** | Every serving route (`popularity_fallback`, `llm_content`, `collaborative_svd` and the `cost_aware:*` variants) ignored user age. The popularity fallback's top titles are mostly R (The Shawshank Redemption, The Godfather, Pulp Fiction, Schindler's List), so under-13 users on that route were always shown R movies. |
| **Window** | From at least 2026-11-09, the earliest serve history we have, until about 06:30 UTC on 2026-12-03. |
| **Fix** | A shared age filter applied on every route, merged in PR #86 at 2026-12-03 05:09 UTC. It was live during the 06:00 UTC hour. |
| **Verified** | No under-13 user was served a movie above PG from 07:00 UTC on 2026-12-03 through the end of the check (00:25 UTC on 2026-12-04). Under-13 traffic stayed normal over that time, at 118–274 requests an hour. |

## The fix (code in the repository)

| Part | Where | PR |
| --- | --- | --- |
| Movie ratings: a `movies.us_certification` column (G/PG/PG-13/R/NC-17, NULL when unrated), filled from the course movie API | `src/database/migrations/add_movie_certifications.sql`, `src/catalog/certifications.py`, `src/catalog/backfill.py`, runbook [`deployment/MOVIE_CERTIFICATIONS.md`](../../../deployment/MOVIE_CERTIFICATIONS.md) | #87 |
| Serving filter: one rule shared by all routes. Under 13 sees G and PG only, 13–17 sees G, PG and PG-13, unrated movies are blocked for both, and an unknown age is treated as under 13 | `src/service/age_policy.py` | #86 |
| Request-time age lookup: when `users.age` is NULL, serving asks the course User API, saves the answer, and fails closed (treats the user as under 13) on a timeout or error | `src/service/user_lookup.py` | #86 |
| Historical user backfill: ages (and later the other profile fields) for existing users | `src/database/backfill_user_ages.py`, runbook [`deployment/USER_AGE_BACKFILL.md`](../../../deployment/USER_AGE_BACKFILL.md) | #88, #89, #90 |
| Tests | `src/tests/test_age_filter.py`, `src/tests/test_movie_certifications.py`, `src/tests/ci_movie_certifications.py`, `src/database/tests/test_backfill_user_ages*.py` | |

The 2026-12-03 age backfill wrote 946,863 ages, with 0 missing and 0 retries. It
skipped 7,777 junk user IDs: 2,785 malformed and 4,992 above the API's maximum ID.

## Scripts

| File | What it answers | Output |
| --- | --- | --- |
| [`1_minor_exposure_audit.sql`](1_minor_exposure_audit.sql) | How many under-13 users were served restricted movies, on which routes and on which days, and how many then watched one. Sections 1–7 are described below. | [`results/1_minor_exposure_audit_2026-12-04.txt`](results/1_minor_exposure_audit_2026-12-04.txt) |
| [`2_hourly_filter_check.sql`](2_hourly_filter_check.sql) | Hour by hour from 2026-12-02 18:00 UTC: under-13 requests, and how many of them contained a movie above PG. | [`results/2_hourly_filter_check_2026-12-04.txt`](results/2_hourly_filter_check_2026-12-04.txt) |

Sections of the audit:

1. Every user by age bracket: under 13, 13–17, adult, and unknown.
2. Headline numbers for under-13 users: how many were served anything, how many were served a disallowed movie, and how many watched anything.
3. Every movie served to under-13 users, by rating.
4. Requests that contained a disallowed movie, by day and route.
5. Everything under-13 users watched, by rating, whether or not we recommended it.
6. Movies we served that the same under-13 user then watched, by rating.
7. 25 example rows: disallowed movies that were served and then watched, with R and NC-17 first. In the saved output the user IDs are replaced with `user_01`, `user_02`, …; a user who appears in two rows keeps the same label.

### Safety

Both scripts only read the real tables: every statement against `users`, `movies`,
`recommendation_serves` and `user_movie_history` is a `SELECT`. The audit builds three
`TEMP` tables (`minors`, `minor_served`, `served_watched`). Postgres keeps those private
to the session and drops them when psql exits, even after a crash or Ctrl+C. Postgres
won't create temp tables inside a `BEGIN READ ONLY` transaction, so the read-only
guarantee comes from the SQL itself, not from a database setting. Each statement has a
15-minute `statement_timeout`. Plain `SELECT`s don't block the API's inserts, so both
scripts are safe to run while serving is live.

### Running on the VM

Copy the scripts to the VM (for example with `scp`), then run them from that folder:

```bash
db() { sudo docker exec -i the-neural-network-database-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -P pager=off'; }

db < 1_minor_exposure_audit.sql | tee ~/minor_audit_$(date -u +%Y%m%dT%H%MZ).txt
db < 2_hourly_filter_check.sql
```

The audit took a few minutes on 2026-12-04, most of it spent building `minor_served`.
To see whether a long run is still making progress, run this from a second session:

```bash
sudo docker exec the-neural-network-database-1 sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT pid, now()-query_start AS running_for, wait_event_type, wait_event, left(query,60) FROM pg_stat_activity WHERE query ILIKE '"'"'%minor_served%'"'"' AND pid <> pg_backend_pid();"'
```

## Results (run 2026-12-04 around 00:20 UTC)

**Population (section 1):** 5,994 users under 13, 5,875 aged 13–17, 962,266 adults, and 9,148 with unknown age.

**What we served under-13 users (sections 2–4):**
- 5,880 of 5,994 under-13 users (98%) were served at least one movie above PG. That covers 90,956 of their 94,518 requests (96%).
- 860,238 of about 1.89M recommended items were R, 378,118 were PG-13 and 127,301 were unrated. 130 users were served NC-17 movies (1,544 items).
- Most of it came from `popularity_fallback`, where every disallowed request included an R movie, and from `llm_content`. `collaborative_svd` contributed only a handful of requests a day.
- The dip on 2026-12-01 is the disk-full outage, not a fix.

**What they then watched (sections 5–6):**
- 4,562 under-13 users watched an R movie that we had recommended to them, across 13,353 user–movie pairs. 16 users did the same with an NC-17 movie, and 2,953 with a PG-13 movie.
- 13,354 of the 19,384 R movies that under-13 users watched (69%) had been recommended to that user.

**Did the fix work? (script 2):**

| Hour (UTC) | Under-13 requests | With a movie above PG |
| --- | --- | --- |
| 2026-12-02 18:00 to 2026-12-03 05:00 | 165–267 an hour | all, or all but one |
| 2026-12-03 06:00 (deploy hour) | 147 | 24 |
| 2026-12-03 07:00 to 2026-12-04 00:00 | 118–274 an hour | **0** |

The hourly disallowed counts for 2026-12-03 (00:00 through the 06:00 deploy hour) add up to
1,267, which matches the 2026-12-03 total in audit section 4 exactly, so the two scripts agree.

## Limits

- **"Watched after we served it" is approximate.** `user_movie_history` keeps only the *last* watch time for each user and movie, so a pair counts if that last watch came after the first serve. It doesn't prove the recommendation caused the watch, because users may have found these popular titles anyway.
- **Ratings and ages are today's values,** not the values at the time of each request. Over a few weeks the difference is negligible for age.
- **Watch history is incomplete.** About 21% of stream records were rejected for unknown movie IDs, so some watches were never recorded.
- **Not yet audited:** the 13–17 bracket (5,875 users), for whom R, NC-17 and unrated count as restricted, and the 9,148 users with unknown age. Serving now treats unknown age as under 13. The header of `1_minor_exposure_audit.sql` explains how to adapt it to 13–17.

## Follow-ups

- Audit the 13–17 and unknown-age groups.
- Delete about 7.8k junk user rows (non-numeric IDs, and IDs above the API's maximum that have no `account_created` event). Check foreign-key references first.
