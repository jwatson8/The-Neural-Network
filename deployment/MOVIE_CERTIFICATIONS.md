# Movie content certifications

This change supplies catalog metadata for Alvajoy's age filter. It does **not**
change serving policy, infer user ages, or retrain the recommendation model.
The existing `users.age` column is nullable; filling it is a separate task.

## Source and decisions

Both checked-in movie datasets (`src/app/data/movies.csv` and the compressed M0
dataset) contain 2,569 movies and **no** `release_dates` or certification column.
They cannot currently supply this backfill. An enriched CSV with that metadata
would be a useful source, but we must not invent ratings from titles or genres.

The course Movie API already supplies `release_dates.results`. The VM check
confirmed a single object for one ID and a list for comma-separated IDs; Toy
Story returned US `G` and Trainspotting returned US `R`. We therefore enrich
existing catalog rows directly from that API, 100 IDs per request (maximum 200),
at most one request per second by default. Individual IDs are URL-encoded so `+`
stays part of the movie identifier. Responses are matched by ID, never position.

Only `iso_3166_1 == "US"` is used. Recognized labels are `G`, `PG`, `PG-13`, `R`,
and `NC-17` ([MPA ratings guide](https://www.filmratings.com/ratings-guide/)).
When US releases disagree, the most restrictive recognized label wins. Blank
release entries are ignored. Missing/foreign-only/unrated metadata is unknown;
an explicit unknown US label alongside a low rating also stays unknown. A known
`R`/`NC-17` remains restrictive even if an unrated release is also present.
`adult=false`, `vote_average`, and user star ratings do not establish suitability.

## Database contract for the serving filter

| `movies` field | Meaning |
| --- | --- |
| `us_certification` | Nullable string: `G`, `PG`, `PG-13`, `R`, or `NC-17`. `NULL` means unknown, **not suitable for all ages**. |
| `certification_source` | Nullable string. This command writes `course_api`; schemas also support `csv` and `manual`. |
| `certification_checked_at` | Nullable UTC timestamp of a completed lookup/import. A checked movie can still have an unknown certification. Transport, JSON and identity failures do not update it; an explicit movie-not-found response records an unknown result. |

The read helper `src.database.interactions.movies.get_us_certifications(ids)`
returns `{movie_id: certification_or_None}` in one query for up to 500 distinct
IDs. An absent key means the movie is missing from the database. An empty input
does not connect to PostgreSQL. It makes no external API calls.

For the course's stated under-18 restriction, the filter should block `R` and
`NC-17` and explicitly handle unknown ratings/ages conservatively. A simple
allowlist is `G`, `PG`, `PG-13` for this specific restriction; that is not a
complete age-by-age suitability policy. Apply the policy to SVD, LLM content,
popularity fallback, and experiment routes before final output. Filling these
fields alone does not prevent restricted recommendations.

## Migration and one-time operation

`src/database/migrations/add_movie_certifications.sql` adds the three nullable
columns and a certification constraint. It is wired into
`src.database.migrations.apply_all`, which the existing Compose
`database-migrate -> database-init` dependency runs before the services start.
It preserves movie IDs, titles, prices, interaction history, and model artifacts.
It can run repeatedly; a five-second lock timeout fails rather than waiting
indefinitely on a busy table. Do **not** rerun the expensive CSV event roll-up.

`movie-certification-backfill` is a manual Compose tool, with `profiles: [tools]`
and `restart: "no"`. Normal deployments do not start it. The command makes one
pass through missing certifications, prints counts, and exits. `docker compose
run --rm` removes its temporary container; the results stay in PostgreSQL.
There is no schedule or periodic background service.

The tool runs separately from the API and Kafka consumer, with a one-connection
database pool, 0.25 CPU limit and 256 MB memory limit. Reads/writes are small
batches; no database transaction is kept open during HTTP requests. Only missing
certifications are filled, so a known/manual value cannot be downgraded by a
concurrent backfill. It does not insert movies or replace other metadata.

Successful lookups with no US certificate remain unknown. An explicit rerun
retries those unknowns and any failed lookups, while skipping known ratings.
HTTP 429 stops the pass with a nonzero exit code; rerun after the rate limit
clears. Successful batches remain saved. Logs expose counts and error types,
not credentials or raw responses. No automatic retries happen after exit.

No new API key is required. By default, the Movie API uses the scheme/host/port
from `USER_LOOKUP_URL_TEMPLATE` with the verified `/movie/{movie_ids}` path and
the existing optional user API bearer token. Optional `.env` overrides:

```dotenv
MOVIE_LOOKUP_URL_TEMPLATE=
MOVIE_API_BEARER_TOKEN=
MOVIE_CERTIFICATION_BATCH_SIZE=100
MOVIE_API_REQUEST_INTERVAL_SECONDS=1
```

## Deploy and verify on the VM

Merge the PR, then deploy latest `main` with the existing **CI and deployment**
workflow. This installs the code and runs the migration; it does not run the
backfill. The command below uses the deployed image and the existing `.env`
settings, including access to the same course API host verified above.

Run this on the VM to populate the catalog once:

```bash
cd /home/the-neural-network
export DEPLOY_TAG="$(cat state/deployed-commit.txt)"
docker compose -p the-neural-network --profile tools run --rm -T \
  --interactive=false movie-certification-backfill
```

The tool's dependency runs `database-init` (and its migration dependency), not
the CSV event roll-up. It exits with counts of requested, updated, certified,
unknown and failed movies. Exit code 1 indicates failed lookups; successful
updates remain saved, and the command is safe to rerun. Unknown movies may
legitimately remain without a US certification.

To check the saved results without calling the Movie API:

```bash
docker compose -p the-neural-network --profile tools run --rm -T \
  --interactive=false movie-certification-backfill \
  python -m src.catalog.backfill --status
docker compose -p the-neural-network exec -T api python - <<'PY'
from src.database.interactions.movies import get_us_certifications
print(get_us_certifications(['toy+story+1995', 'trainspotting+1996']))
PY
```

The sample should show Toy Story as `G` and Trainspotting as `R`. Inspect the
status counts to see real coverage; unknown movies can legitimately remain.
If lookups fail, inspect error types and the API configuration rather than
treating unknown records as safe.

For a small trial before the full pass, add `--limit 10`:

```bash
docker compose -p the-neural-network --profile tools run --rm -T \
  --interactive=false movie-certification-backfill \
  python -m src.catalog.backfill --limit 10
```

This is a real metadata update, capped at ten pending movies. An already-filled
catalog may have no pending records. Exit code 1 means one or more lookups failed;
successful records remain saved. The recommendation API continues running.

## Validation

Unit tests cover country selection, conflicting/unrated metadata, ID matching,
URL encoding, pagination, API errors, concurrent manual changes, one-time command
exit behavior and fill-only persistence. Docker CI migrates a legacy PostgreSQL table twice,
checks that title/license data survives and rejects invalid certifications, then
runs the existing API and model-switch smoke checks. Production enrichment
counts and recommendation-age enforcement must be verified after deployment.
