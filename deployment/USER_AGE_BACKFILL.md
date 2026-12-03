# Historical user age backfill

Use this one-off job to populate missing `users.age` values for incident
investigation and postmortem analysis. The column already exists. No migration
is required. The job fills only NULL ages on existing users. It runs independently
of recommendation serving, Kafka, cold-start jobs, and LLM profile generation.

## Prepare the approved VM and image

Run these commands from the deployed checkout on the authorized VM, normally
`/home/the-neural-network`. Confirm the existing `database` service is healthy.
The `the-neural-network` Compose project defines `cold-start-worker` under the
`live` profile. The one-off command below uses its network and environment and
replaces its normal worker command. `--no-deps` leaves service startup alone.

Keep the VM's existing `.env` private. Compose maps `POSTGRES_PASSWORD` and the
configured `POSTGRES_DB` and `POSTGRES_USER` to the worker's database connection
settings. `USER_API_BEARER_TOKEN` comes from that same private configuration when
the API requires it. Export the confirmed bulk URL template as
`USER_BULK_LOOKUP_URL_TEMPLATE` in the Docker operator's shell and pass it by name.
It takes precedence over `USER_LOOKUP_URL_TEMPLATE`, which the live worker uses
for single-user lookups. Keep its value out of command history and logs. Keep
`DATABASE_ECHO` disabled. Normal deployment already records its image tag in
`state/deployed-commit.txt`.

```sh
export DEPLOY_TAG="$(cat state/deployed-commit.txt)"
docker compose -p the-neural-network --profile live ps database
docker compose -p the-neural-network --profile live run --rm --no-deps -T \
  --pull never cold-start-worker cat /app/build-revision.txt
docker compose -p the-neural-network --profile live run --rm --no-deps -T \
  --pull never cold-start-worker python -m src.database.backfill_user_ages --help
```

Compare the revision to the approved build. The module invocation should display
its CLI help. Use the normal deployment process if the image is absent or stale.

## Verify the API contract

Confirm the exact bulk route, allowed authentication, and request encoding with
the API owner or an approved test environment. The adapter expects a direct
HTTP GET with individually URL-encoded IDs and literal comma separators in one
`{user_ids}` or `{user_id}` path or query slot. It expects one object containing
the `users` array. Each record must contain the exact requested string
`user_id`, including leading zeros, and may contain `age`. A missing or null age
leaves the database value NULL. An omitted requested ID is counted as a missing
user. Confirm those omission semantics against the course API. Confirm with the
API owner or a permitted bulk test that 200 IDs work in one request with the
configured route and encoding. Use the CLI's write-free sample, capped at 20
candidates, to check the response from the VM.

Run only one backfill at a time. Confirm a course API request budget and use it
in the commands below. **1 request per second is illustrative.** The configured
cap covers retries.

```sh
backfill() {
  docker compose -p the-neural-network --profile live run --rm --no-deps -T \
    --pull never -e USER_BULK_LOOKUP_URL_TEMPLATE cold-start-worker \
    python -m src.database.backfill_user_ages "$@"
}

# Database-only preview. No writes or HTTP requests.
backfill --dry-run --limit 100

# Set APPROVED_BULK_RPS to the rate agreed with the API owner.
# Read-only sample. Review matched and missing counts and average API latency.
backfill --verify-api --limit 20 --max-requests-per-second "${APPROVED_BULK_RPS:?set approved rate}"
```

A response with zero matched records provides no evidence about identity or age
mapping. Investigate mismatched identities, contract failures, and surprising
missing or invalid counts before proceeding. Keep identifiers, ages, bearer
tokens, and raw response bodies out of shared logs or tickets.

## Apply and monitor

After contract, request-rate, and disposable PostgreSQL concurrency verification,
record the aggregate baseline below. Run a limited apply before removing the
candidate cap. An explicit `--apply --confirm-api-contract` enables writes.

```sh
# Limited apply, at most two full 200-ID batches.
backfill --apply --confirm-api-contract --batch-size 200 --limit 400 \
  --max-requests-per-second "${APPROVED_BULK_RPS:?set approved rate}" --api-retries 2 --api-timeout 3

# Full apply after reviewing the limited run.
backfill --apply --confirm-api-contract --batch-size 200 \
  --max-requests-per-second "${APPROVED_BULK_RPS:?set approved rate}" --api-retries 2 --api-timeout 3
```

Batches default to 200 IDs. Requests are sequential and unpaced when the rate
option is omitted. The request timeout defaults to 3 seconds. Transient failures
get two retries by default, configurable from zero to five. Backoff uses jitter
and caps the retry delay at 30 seconds, including a valid `Retry-After`. Pacing
may lengthen the wait. Authentication and contract errors stop immediately.
A batch failure or exhausted retries returns a nonzero exit status.

Watch the aggregate progress and summary lines for retries and failed batches.
Compare serving latency and errors in the existing monitoring dashboards with
their pre-run baseline. Check database lock waits in `pg_stat_activity` and
watch database resource usage and course API throttling during the limited run.
Pause or stop if these regress. Estimate total time by dividing the baseline
NULL count by the measured `users_per_second` from a representative apply run.
Use end-to-end throughput, including retries, pacing, and writes. A small API
sample measures request latency only.

Use Ctrl-C to interrupt the foreground job. Confirm it has stopped before
rerunning. Committed batches remain in place, and the NULL guard protects ages
written by serving or earlier backfill attempts. A rerun starts a new scan with a
new UTC cutoff and can retry unresolved users. Each invocation uses one cutoff
across separate page transactions. Missing users and invalid ages can remain NULL
after a successful scan, and a later scan may find additional candidates. The
backfill stores the age supplied at lookup time. Historical analysis that needs
age as of an incident requires a source with that time reference.

## Verify database results

Run this read-only aggregate once before apply and once afterward using the
same recorded UTC cutoff. The audit cutoff fixes the comparison cohort
independently of the CLI's per-run cutoff. Choose a quiet period for these
counts, which can scan the user table.

```sh
audit_cutoff="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
# Reuse the same audit_cutoff value for the after query.
docker compose -p the-neural-network --profile live exec -T database \
  sh -c 'exec psql -X -v ON_ERROR_STOP=1 -v audit_cutoff="$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  sh "$audit_cutoff" <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '30s';
SELECT count(*) AS historical_users,
       count(age) AS populated_ages,
       count(*) FILTER (WHERE age IS NULL) AS remaining_null_ages,
       count(*) FILTER (WHERE age < 0) AS negative_ages
FROM users
WHERE first_seen <= :'audit_cutoff'::timestamptz;
COMMIT;
SQL
```

Compare the populated and remaining NULL counts with the job summary. Concurrent
serving writes and differences between the audit and job cutoffs can affect the
comparison. Preserve aggregate verification evidence and investigate unexplained
differences before running another apply.
