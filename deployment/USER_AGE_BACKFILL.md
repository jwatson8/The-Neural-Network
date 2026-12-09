# Historical user backfill (age and details)

A one-off job that fills `users.age`, `occupation`, `gender`,
`self_description_likes` and `self_description_dislikes` from the course User API.
No migration is needed. Each column is written only while it is still NULL, so
values set by serving are never overwritten, and it is safe to rerun.

The first full run (2026-12-03) saved age only. Since 2026-12-09 the job saves
every field, so a new full run revisits the ~947k users that run filled: they
have an age but no details. It runs independently of
recommendation serving, Kafka, cold-start jobs and LLM profile generation.

## API contract (verified 2026-12-02 from the VM)

- `GET http://<courseURL>:8080/user/1,2,3` returns a JSON array of user objects
  with integer `user_id`, `age`, `occupation`, `gender`, `self_description_likes`
  and `self_description_dislikes`. No token needed.
- 200 IDs per request works (about 66 KB, a few milliseconds).
- If **any** requested ID is unknown, the whole request fails with
  `HTTP 400 {"message": "user not found"}`.
- The API knew IDs **1..992619** with no gaps (largest ID found by binary search;
  a random 200 from that range all returned).

## What the job does

1. Finds the API's largest ID by binary search over single-ID requests (about
   31, paced like any other request) and logs it as
   `user_age_max_id_probe max_user_id=...`. `--max-user-id N` skips the probe.
   The search assumes API IDs run 1..N without gaps, which held on 2026-12-02.
   It uses the API's maximum, not the database's: the database's largest
   numeric ID is junk (2147067285).
2. Fixes a UTC cutoff and pages through users never stored from the API: `age IS
   NULL`, or all four detail fields NULL, with `first_seen <= cutoff`, ordered by
   `user_id` as text, up to 200 per page. Users with some details already came
   from the API (serving saves the whole record), so they are skipped.
3. Skips junk IDs without a request: anything that is not a plain number (no
   sign, no leading zero), and numbers above the API's largest ID. On 2026-12-02 the
   users table held 2,784 non-numeric and 4,982 out-of-range junk stubs.
4. Sends one GET per page. If it fails with "user not found", the page is split in
   halves until the unknown IDs are isolated; those count as missing users and the
   rest of the page is still filled.
5. Writes the page in one UPDATE that sets each column with
   `coalesce(column, new value)`, only for rows with something NULL to fill.
   Each detail field is checked on its own (type, length, no NUL characters);
   an invalid value is counted in `invalid_details` and left NULL.

Any other error (auth, wrong response shape, write failure, exhausted retries)
stops the run with a nonzero exit; committed pages stay. Transient errors (429,
5xx, timeouts, connection resets) get two retries by default, with jittered
backoff capped at 30 seconds including `Retry-After`. The rate cap covers
retries. Progress and summary lines are JSON counts only, with no IDs or ages.

Modes: `--dry-run` (the default) reads the database only. `--verify-api` calls the
API for at most 20 candidates and never writes. `--apply --confirm-api-contract`
is the only mode that writes. `--verify-api` and `--apply` probe the largest ID
first; `--dry-run` makes no API calls at all.

## Run it on the VM

From `/home/the-neural-network`. Your user cannot read `.env`, so `docker compose`
needs `sudo`. `DATABASE_ECHO` must be off.

```sh
export DEPLOY_TAG="$(cat state/deployed-commit.txt)"
export APPROVED_BULK_RPS=1          # agreed request rate for the course API

backfill() {
  sudo DEPLOY_TAG="$DEPLOY_TAG" docker compose -p the-neural-network --profile live \
    run --rm --no-deps -T --pull never cold-start-worker \
    python -m src.database.backfill_user_ages "$@"
}

# 0. The image matches the deployed commit
sudo DEPLOY_TAG="$DEPLOY_TAG" docker compose -p the-neural-network --profile live \
  run --rm --no-deps -T --pull never cold-start-worker cat /app/build-revision.txt

# 1. Database-only preview
backfill --dry-run --limit 1000

# 2. Read-only API check on up to 20 users: check the probed max_user_id
#    (992619 on 2026-12-02), that matched_records is > 0, and that the summary's
#    details_retrieved counts are > 0 (all zeros means the API's field names differ)
backfill --verify-api --limit 20 --max-requests-per-second "$APPROVED_BULK_RPS"

# 3. Limited write: two pages
backfill --apply --confirm-api-contract --limit 400 \
  --max-requests-per-second "$APPROVED_BULK_RPS"

# 4. Full run
backfill --apply --confirm-api-contract \
  --max-requests-per-second "$APPROVED_BULK_RPS"
```

The job uses `USER_LOOKUP_URL_TEMPLATE` from `.env` (`.../user/{user_id}`); the
comma-joined IDs fill that slot. `USER_BULK_LOOKUP_URL_TEMPLATE` overrides it if
exported and passed with `-e USER_BULK_LOOKUP_URL_TEMPLATE`.

About 965,800 in-range users were missing an age on 2026-12-02: roughly 4,830
requests, or about 80 minutes at 1 request per second. A details run after the
age-only run covers about the same number of users and takes about as long. Use `users_per_second`
from step 3 for a better estimate. In the summary, check `batches_split` and
`missing_users`: both should be near zero inside the API range. If they are
not, the API's IDs have gaps, and the probed maximum may also be too low: pass a
known value with `--max-user-id` instead. Watch serving
latency, database lock waits (`pg_stat_activity`) and API throttling during
step 3, and stop with Ctrl-C if they regress. Rerunning picks up where the
previous run left off, because filled users drop out of the candidate list.
Users whose API record has none of the four detail fields stay candidates and
are fetched again on every rerun; `details_retrieved` shows how many had each.

The stored age is the age the API reports now, not the age at the time of any
historical event.

## Verify database results

Run once before step 3 and once after step 4 with the same `audit_cutoff`.

```sh
audit_cutoff="$(date -u +%Y-%m-%dT%H:%M:%SZ)"   # reuse this value for the after query
sudo docker compose -p the-neural-network --profile live exec -T database \
  sh -c 'exec psql -X -v ON_ERROR_STOP=1 -v audit_cutoff="$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  sh "$audit_cutoff" <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '30s';
SELECT count(*) AS historical_users,
       count(age) AS populated_ages,
       count(*) FILTER (WHERE age IS NULL) AS remaining_null_ages,
       count(gender) AS populated_genders,
       count(occupation) AS populated_occupations,
       count(*) FILTER (WHERE occupation IS NULL AND gender IS NULL
                          AND self_description_likes IS NULL
                          AND self_description_dislikes IS NULL) AS no_details
FROM users
WHERE first_seen <= :'audit_cutoff'::timestamptz;
COMMIT;
SQL
```

After the full run, `remaining_null_ages` and `no_details` should be close to
the junk count (about 7,800) plus users first seen during the run. Serving writes between the
two queries also affect the comparison.
