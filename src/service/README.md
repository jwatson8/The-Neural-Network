# Recommendation service

Run from the repository root. The serving entry point is `src.service.api:app`.
See [the deployment guide](../../deployment/README.md) for the VM instructions.

```sh
python -m pip install -r src/requirements-service.txt
python -m src.model.prepare
python -m flask --app src.service.api run --host 127.0.0.1 --port 8082
```

Production uses Gunicorn in Docker. The API loads `artifacts/model.joblib` once,
returns plain comma-separated catalog IDs, and uses PostgreSQL interactions for
saved LLM profiles, pending jobs, stream events, recommendation audits, LLM usage,
and captured course requests. Warm users use SVD; users with saved profiles use the
trained TF-IDF features; users awaiting profiles receive popularity recommendations.

SVD is used only when the loaded model includes interactions with at least
**10 distinct movies** for the user. Repeated video minutes, repeat ratings, and
watching then rating the same movie count as one movie; account creation does not
count. The request also reads `user_movie_history` to exclude movies seen since the
model was trained. New history does not update SVD factors: users below the trained
threshold use a saved profile or popularity fallback until retraining and promotion.
SVD eligibility comes from the trained bundle even if the live history table has no
rows for the user. A user first created by the recommendation endpoint is queued
atomically for profile generation and receives popularity on that request; existing
users without a profile receive popularity without a new job. Experiment assignment
is deferred on that first request.

**Age filtering.** Every request resolves the user's age before routing
(`service/user_lookup.py`). A saved `users.age` is used directly. When it is NULL
(new users and stub rows created from Kafka alike), the API calls the course User
API (`USER_LOOKUP_URL_TEMPLATE`, timeout `USER_AGE_LOOKUP_TIMEOUT_SECONDS`, default
0.1 s) and saves age, occupation, gender, and self-descriptions to `users` (each
field is validated on its own, so one bad value does not drop the others). A
timeout, error, 404, or missing age is served as under 13 and retried on the next
request. `service/age_policy.py` then removes blocked movies before ranking on
every route (SVD, LLM profile, popularity, and cost-aware Treatment candidates):
under 13 may see only `G`/`PG`; 13-17 may also see `PG-13`; adults are unfiltered.
Any other `movies.us_certification`, including NULL (NR, unrated, or not yet
backfilled), is blocked for minors. Certifications are cached per loaded catalog
and refreshed every five minutes. The `movies.us_certification` backfill must run
before deployment: with no certifications, minors receive no movies and the
request returns 500. Each `recommendation` log line records `policy`,
`age_source`, `age_bracket`, and `age_lookup_ms`.

`GET /database/summary` is public and returns row counts for each application table.
`GET /database/cold-start-jobs?status=pending&offset=0&limit=50` returns paginated
job status, attempts, and timing information (maximum 100 rows per page). These
read-only endpoints omit user IDs, profile text, raw Kafka lines, and error details.

`GET /recommend/<user_id>` validates the route value and query parameters before
inference, then validates the generated comma-separated response. Invalid requests
return 400; invalid generated output returns 500. Validation logs are sanitized
and do not include raw request or response values.

The live Compose profile adds `src.service.profile_worker`, an SSH tunnel
sidecar, and `src.service.course_stream`. The consumer shares the tunnel's
network namespace and reaches Kafka through `127.0.0.1:9092`; Kafka SASL
authentication remains configured independently. Kafka account-created events are persisted to
PostgreSQL `stream_events` as `account_created` records and enqueue profile jobs
only when no profile is already saved;
recommendation requests are captured separately as course-request evidence.
Watch and rating events use the course stream formats
`time,user_id,GET /data/m/<movie_id>/<minute>.mpg` and
`time,user_id,GET /rate/<movie_id>=<rating>`.
Movie IDs are opaque catalog keys: the consumer percent-decodes the path segment
but does not convert plus signs, punctuation, or titles. The referenced movie must
already exist. Every observed stream user receives an idempotent minimal local
row because the unkeyed Kafka topic cannot guarantee cross-partition account order;
only explicit account events and API activity enqueue profile generation.
Kafka user IDs must be positive ASCII integers without leading zeros (the course
User API's format); malformed identifiers are rejected before user or event
persistence. `/recommend` serves malformed IDs kid-safe popularity results but
writes no user row, profile job or serve record for them.
Each record is keyed by
its Kafka topic, partition, and offset for replay-safe persistence; accepted watch
and rating events update `user_movie_history`, and watches also create licensing
charges.
Each Kafka poll is validated and persisted through bulk user/movie lookups, stream
insertion, history projection, licensing, course-request capture, and account-job
enqueueing. Validation failures are aggregated into the existing data-quality log
without raw input. Database errors escape before
the consumer commits the polled batch, allowing Kafka redelivery after restart;
there is no in-process retry/backoff loop for these errors. User API and LLM calls
run only in the worker. The worker validates preference fields and structured LLM
output, persists results, and retries failures. The live User API mapping still
depends on confirming its identity/field contract. No service activation is implied
until real connections and credentials are configured. Empty descriptions
deliberately use popularity.

`KAFKA_MAX_POLL_RECORDS` defaults to 1000. Every
`KAFKA_METRICS_INTERVAL_SECONDS` (default 30), `course_stream_metrics` logs report
records processed per second, total lag, and maximum single-partition lag. Batch
logs include inserted/duplicate counts, validation outcomes, and processing time.

Existing VM `.env` values override this default. Set
`KAFKA_MAX_POLL_RECORDS=1000` there, then apply it from the deployment directory:

```bash
docker compose -p the-neural-network up -d --no-deps course-stream
docker compose -p the-neural-network exec -T course-stream printenv KAFKA_MAX_POLL_RECORDS
```

Compare ten-minute intervals before and after the change: backlog reduction,
throughput, rejected records, and recommendation latency (under 600 ms). Polls
contain up to 1000 records; smaller batches are normal. Larger batches may add
database contention; if performance worsens, set the value back to 200 and repeat
the command above. Keep the Kafka group unchanged to resume its saved offsets.
This setting does not change the course movie API's 200-ID bulk-request limit.

Alvajoy's Flask application factory and route split are retained. The request path
does not reload the movie catalog or transform every movie on each cold request.
Raw descriptions do not bypass the LLM or prevent queueing. Initial users, movies,
and events can be loaded idempotently into PostgreSQL with `src.database.roll_up`.

Tests: `python -m unittest discover -s src/tests -v`.

## Experiment Serving

Experimentation is opt-in with `EXPERIMENTS_ENABLED=true`. List experiment
candidates in priority order in `deployment/experiment.json`:

```json
{
  "experiments": [
    {"name": "women-popularity-boost", "treatment": "women_popularity_boost",
     "traffic_allocation": "0.5", "treatment_allocation": "0.5"},
    {"name": "cost-candidate", "treatment": "cost_aware_rerank",
     "traffic_allocation": "0.25", "treatment_allocation": "0.5"}
  ]
}
```

The API reads the declaration at startup and resolves current experiment rows per
request. For an unassigned user it visits running, scheduled candidates in
declaration order, skips ineligible candidates and traffic bucket misses, and
stops at the first enrollment. Control and Treatment allocation remains sticky
using the existing per-experiment SHA-256 buckets. Duplicate names are invalid.
An empty array disables enrollment and serving through this declaration. The old
single-object form is still accepted. Tests may pass `EXPERIMENT_ID` and
`EXPERIMENT_TREATMENT` directly to the factory.

An existing running or paused assignment reserves the user before candidate
selection. Running assignments serve inside their configured window when the
user is eligible. Paused, out-of-window, or ineligible assignments use normal
serving while keeping the reservation. Resume restores the same assignment and
variant. Completing or aborting releases the reservation and retains assignment
history. PostgreSQL enrollment locks the canonical user row before checking
reservations and holds a shared experiment lock until commit, allowing separate
users to enroll independently.

Before API startup, `experiment-sync` validates and applies the declaration
transactionally. It creates or starts declared experiments and preserves paused,
terminal, and unrelated experiments. Changed policy, pin, or allocation needs a
new name. All declarations use the existing app-wide Control and Treatment model
pins, which must both be set and match for this deploy workflow. Use
`deployment/end_experiment.sh <name>` to explicitly complete an experiment, with a
name required when multiple experiments are declared.

The previous single-experiment sync command cannot read an ordered array and
can complete other experiments when given a single declaration. Keep that sync
disabled if rolling back to the old application while concurrent experiments
remain active.

`create_app(..., experiment_manager=None, treatment_server=None,
experiment_eligibility=None)` accepts injectable dependencies. The optional
eligibility callback receives a `ServingRequest` and must return a boolean; the
default admits all validated users. Existing users are ensured before eligible
assignment decisions. A callback/Manager failure uses normal serving without an
experimental exposure. A persistent general database outage still returns 503
through the existing audit/history handling. Setting the app's enable flag false
also stops decisions for an app constructed with experimentation enabled.

Control is the existing SVD/profile/popularity pipeline, declared by
`CONTROL_SERVING_POLICY` (default `legacy+age_filter_v1`, the legacy pipeline
plus the age filter; experiments must name this as their Control policy). Its version is the loaded bundle's
embedded version or the existing configured `MODEL_VERSION`; unknown versions
cannot establish an exposure. A matching Control policy includes the pipeline's
normal cold-start/popularity paths. Their actual routes remain unchanged.

`service.experiment_routing` defines the hosting boundary:

```python
TreatmentServer(request: ServingRequest, decision: ExperimentDecision) -> ServingResult
RecommendationRouter.serve(request, decision, control) -> ServingResult
```

The request includes user ID, immutable excluded movie IDs and `k=20`. The trusted
hosting adapter must report recommendation IDs, actual model version, actual route,
actual policy, fallback path, and whether the request was fulfilled. It must run the requested policy/model pin rather than echoing decision metadata.
Optional `policy_version` distinguishes a policy/configuration version from the
actual `model_version`; older adapters retain their model-version matching contract.
Multi-model hosting is not supplied. Alvajoy can inject an adapter at app construction
without changing the Flask request path.

Absent Treatment, inference exceptions, invalid/empty/duplicate/seen outputs,
unfulfilled requests, fallback metadata, or policy/version mismatches all use the
legacy pipeline and produce no Treatment exposure. A Control mismatch likewise
uses its actual version/route without an exposure. Control inference failures keep
the existing 500/503 behavior. HTTP output stays plain comma-separated IDs.

## Exposure Attribution

Assignment and exposure are distinct. The Manager commits assignment before
inference. One successful recommendation audit is then written per request, with
`experiment_assignment_id` only when the assigned policy/version was fulfilled
and the final response passed validation. The interaction verifies the assignment
exists and belongs to the user. Failed inference/output creates no serve; audit
failure returns 503 and rolls back. Failed/unsupported Treatment assignments remain
available for intention-to-treat analysis, while fallback serves have a NULL FK.

Serve rows retain actual route/version and IDs. Structured `experiment_serve` logs
add request ID, intended assignment/variant, valid exposure assignment, actual
policy, fallback path and decision reason. Policy/fallback fields have no dedicated
database columns; retain these logs if detailed fallback analysis is needed.

Exposure here means a validated server-side 200 response with a committed audit,
not acknowledged client receipt. Audit must commit before returning so failures
can still return 503; WSGI cannot prove delivery or roll back a client disconnect.
In-flight requests may finish after pause/expiry. No schema changes are introduced.

Kafka watch/rating events and licensing charges do not carry serve/assignment IDs.
User-level intention-to-treat joins must use assignment time and experiment windows,
including users with no exposure. Event-level joins still require a predefined
attribution window/rule; existing rating attribution can credit multiple models.
No client delivery, engagement, licensing savings or statistical confidence is
inferred from a successful serve alone.

Focused offline tests use real isolated assignment/audit persistence and injected
stub serving, with no live hosting or production experiment data:

```sh
python -m pytest src/tests/test_experiment_api.py src/tests/test_service.py
```


## Cost-aware Treatment

The optional built-in `CostAwareTreatmentServer` expands candidates from the same
SVD, saved-profile, and popularity paths, then applies a catalog-license-cost
penalty. It serves when the declared experiment's treatment is
`cost_aware_rerank`.

Use policy `cost_aware_rerank` and generate its version with
`treatment_version(actual_model_version, CostAwareConfig(...))`. The actual bundle
version remains in recommendation audits; policy/configuration version and the
underlying route are recorded separately in structured logs. Reference ranking
prices come from `movies`, not the observed `licensing_costs` ledger.

See [Cost-aware Reranking](../experimentation/cost_aware_reranking.md) for the
scoring equation, conservative lambda default, bounded pool/lookup behavior,
missing-price rules, injection contract, diagnostic command and limitations.

## Women's Popularity Boost Treatment

`WomenBoostTreatmentServer` (`service/women_boost_treatment.py`) reranks the top
100 popularity-fallback candidates for women only, adding
`0.2 * ln(share of women's 7+ ratings)` from the static file
`experimentation/data/women_popularity_boost.json`. It serves when the declared
experiment's treatment is `women_popularity_boost` (it cannot be combined with an
injected Treatment). While enabled, only users whose stored gender is `F` are eligible; men and unknown
gender are never enrolled; `deployment/experiment.json` enrolls 50% of women, half
in each arm. Treatment women on LLM or SVD routes get the normal list as a fulfilled
Treatment serve (route `women_boost_passthrough:<route>`), so both arms record
exposures on every route. `experiment-sync` records the Treatment version, the same value as
`python -m src.experimentation.women_boost version --model-version <MODEL>`.
See [the runbook](../../deployment/WOMEN_BOOST_EXPERIMENT.md) for the switch-over.
