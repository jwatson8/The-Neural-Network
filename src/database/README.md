# Recommendation Database

## Tech Stack

The database uses PostgreSQL, with functionality provided by SQLModel, SQLAlchemy,
and Psycopg.

## Organization

The database is organized by table and table-specific interactions. There are 20 tables:

`stream_events`, `course_requests`, `user_movie_history`, `recommendation_serves`, `users`,
`llm_usage`, `movies`, `cold_start_jobs`, `cold_start_profiles`,
`data_quality_logs`, `model_logs`, `licensing_costs`, `monitoring_runs`,
`monitoring_model_accuracy`, `monitoring_route_latency`, `monitoring_disk_usage`, `experiments`,
`experiment_assignments`, `experiment_reports`, and `rejected_requests`.

Tables have a corresponding module under `src/database/interactions`, except
`monitoring_model_accuracy` and `monitoring_route_latency`, whose child rows are managed atomically through the
`monitoring_runs` module. Public functions validate inputs through `schemas.py`, own
their database transaction, and commit on success or roll back on failure.

## Using the Interaction API

Import table interaction modules from the central `src.database.interactions`
package. For example:

```python
from src.database.interactions import stream_events, users

user = users.create(user_id="42", age=31, occupation="programmer")
event = stream_events.create(
    user_id=user.user_id,
    event_type="watch",
    movie_id="twelve+monkeys+1995",
    event_time="2025-01-01T00:00:00Z",
)
```

This example assumes the referenced movie already exists in the catalog.

Normalize incoming data, then unpack it into the relevant function:

```python
normalized_user = {"user_id": "42", "age": 31}
users.create(**normalized_user)
```

There are also batch operations. For example:

```python
skipped_user_ids = users.create_missing_many([
    {"user_id": "42", "age": 31, "occupation": "programmer"},
    {"user_id": "43", "age": 27, "occupation": "designer"},
])
```

In this example, `skipped_user_ids` contains IDs that already existed and were left
unchanged. An empty list means both users were created. Invalid or duplicate input
fails the entire batch before any records are written.

For replay-safe event ingestion, normalize a Kafka poll batch and provide stable
event UUIDs:

```python
inserted_count = stream_events.create_many(normalized_events)
```

The batch is written in one transaction. Duplicate event UUIDs are skipped, and the
function returns the number of newly inserted events. Newly inserted watch and
rating events update `user_movie_history` in the same transaction. Application
callers write through `stream_events`; `user_movie_history` exposes read operations.

Each history row records `last_recorded_watch_at`, `last_recorded_rating_at`, the
latest rating, and whether the most recent accepted rating changed its predecessor.
Older and equal-time events remain in `stream_events` but do not regress the
materialized history row.

The course Kafka consumer routes account-created events through the service store
to `src.data_quality.ingestion.persist_stream_event`, which delegates validation
to `stream_events.create_many`. Event IDs are stable for a Kafka topic/partition/
offset, so replayed records are deduplicated. Invalid records produce sanitized
validation logs. Database errors are not converted to validation failures; they
propagate before the consumer commits its polled batch, leaving it available for
Kafka redelivery after restart. Recommendation-request lines are stored separately
in `course_requests`, not as interaction events.

New watch events also derive immutable licensing charges in the same transaction.
The first watch for a user/movie pair is charged. Later watches are charged only
when their event time is at least 24 hours after the preceding accepted watch.

### Rolling retention

`stream_events` stores one row per watched minute (~60M rows/day at course
volume), so it is a rolling window rather than a permanent record. The
`stream-retention` service (`python -m src.database.retention`) deletes rows
whose `stored_at` is older than `STREAM_EVENTS_RETENTION_DAYS` (default 4,
minimum 3) every hour. Derived state is kept: `user_movie_history` and
`licensing_costs` rows are never purged, and `licensing_costs.source_event_id`
is a logical link (no foreign key) that may point at a purged event. Replaying a
purged Kafka offset re-inserts the event but cannot charge it again, because
history already records a newer or equal watch time.

## Search Functionality

The append-only tables are `stream_events`, `course_requests`, `licensing_costs`,
`recommendation_serves`, `llm_usage`, `data_quality_logs`, `model_logs`,
`monitoring_runs`, `monitoring_disk_usage`, and `rejected_requests`.

Immutable interaction records can be searched in bounded pages. One intended use is
a daily incremental job. In that case, use the stream event storage time so late
activity enters the next storage-day batch while retaining its original `event_time`.

For example:

```python
from datetime import UTC, datetime

start = datetime(2026, 11, 1, tzinfo=UTC)
end = datetime(2026, 11, 2, tzinfo=UTC)
cursor = None

while True:
    page = stream_events.search(
        start=start,
        end=end,
        time_basis="stored_at",
        cursor=cursor,
        limit=1000,
    )
    process(page.records)
    if page.next_cursor is None:
        break
    cursor = page.next_cursor
```

LLM usage, recommendation serves, data-quality logs, and model logs provide the
same cursor pattern using their respective timestamps. Search boundaries must
include a timezone; the start is inclusive and the end is exclusive. Reuse the
same window and filters when passing a cursor to the next search call.

Model training and test results are recorded independently from data-quality
findings. Training logs identify the source table, storage-time window, row count,
and optional artifact size. Test logs identify the test and store its named metrics
as a JSON object.

Updates raise a named error when the target does not exist. Validation and database
constraint errors remain distinct so callers can choose whether to reject, retry,
or dead-letter an input. Example:

```python
from src.database.interactions import RecordNotFoundError, users

try:
    users.update("42", occupation="programmer")
except RecordNotFoundError:
    users.create(user_id="42", occupation="programmer")
```

Every public function in `interactions/` documents its inputs, result, and behavior
for editor hover help. Application and automation code should import these table
modules from `src.database.interactions`; it should not import SQLModel tables or
functions whose names begin with an underscore.

## Rejected Kafka Records

`rejected_requests` stores one row per course-log record the Kafka consumer
could not accept, including lines too malformed to identify. Each row is keyed by
its Kafka position (`topic`, `partition_id`, `offset_id`); its `event_id` is the
same `uuid5` the consumer derives for stream events, so it lines up with
`data_quality_logs.event_id`. Rows keep the original line (escaped where it is not
valid UTF-8, truncated to 1 KiB with `raw_line_truncated` set), the user ID
exactly as sent even when invalid, the parsed event time when there is one, an
`event_kind` (`account`, `watch`, `rating`, `recommendation`, `unknown`), a
`reason`, and the structured errors (`loc`, `type`, `msg`).

Reasons: `invalid_encoding`, `malformed_line` (not `time,user,event`),
`unrecognized_event`, `invalid_user_id`, `invalid_event_time`, `invalid_field`
(schema validation failed), and `unknown_movie`.

The consumer does not write these rows yet. When it does, it should call
`create_many` once per poll, before `consumer.commit()`, and let database errors
propagate like the other batch writes so the poll is retried. Writes are
idempotent per Kafka position, so replaying an uncommitted poll adds nothing.

```python
from src.database.interactions import rejected_requests

rejected_requests.create_many([
    {"topic": record.topic, "partition_id": record.partition,
     "offset_id": record.offset, "raw_line": record.value,
     "reason": "invalid_user_id", "event_kind": "watch",
     "user_id": user_id, "event_time": parsed_time, "error_details": errors},
])
```

The monitoring worker counts these rows per five-minute bucket, by reason, into
`monitoring_runs`, where the Grafana **Kafka Rejections** dashboard and its alerts
read them (see `src/monitoring/README.md`).

Read rows with `get(event_id)`, `list_records`, or the cursor-based `search`
(filters: `received_at` window, `topic`, `event_kind`, `reason`, `user_id`).
Every unrecognized line is kept, so plan retention if the topic carries a lot of
unrelated traffic.

Existing databases get the table from `python -m src.database.migrations.apply_all --apply`.

## Initial Data Roll Up

The system requires initial data, which is provided by the existing CSV snapshots.

`roll_up.py` is exclusively for the initial users, movies, and events snapshot. It
inserts missing users and movies without replacing existing source data, derives
`user_movie_history` and `licensing_costs`, uses deterministic event IDs, and is
safe to rerun. Its JSON report includes created counts and skipped IDs. Live
services and Kafka consumers must use the interaction API instead.

```sh
docker compose run --rm database-roll-up
```

Normal Compose startup runs this idempotent roll-up before starting the API. Running
the command manually is useful for backfills or verifying a standalone database.

## Running in Production

Back up an existing database before deploying updated services. Set a secure
`POSTGRES_PASSWORD` in `.env`, then run:

```sh
docker compose up -d database database-init
docker compose ps
```

## Tests and Schema Changes

Run the focused database tests with:

```sh
python -m unittest discover -s src/database/tests -v
```

`database-init` creates tables only in an empty schema. For existing databases it
checks required tables, columns, and the nullable, validated experiment assignment
FK without issuing DDL. Missing or partial schemas stop initialization with an
explicit migration error. `create_all()` is never used to fill gaps in an existing
schema; previous automatic column type adjustments are also no longer performed.

Compose runs the dedicated `database-migrate` job after PostgreSQL is healthy.
The `apply_all` runner applies the independently owned experiment migration and
then the monitoring migration before `database-init`, roll-up, and the API;
a migration failure blocks those dependent services. The job bootstraps the full
schema only when empty, under the migration transaction and advisory lock.
`initialize.py` itself continues to verify existing schemas without migrating.

The migration can also be run separately with database connection settings:

```sh
python -m src.database.migrations.apply_all --apply
python -m src.database.initialize --check
```

The standalone command requires the existing base tables. Compose adds the explicit
`--bootstrap-if-empty` option for first-time setup. Back up first, run the migration,
verify the schema, and then start updated services.

Each migration remains transactional and safe to rerun, with its own advisory lock
and timeouts. `add_experimentation_schema` owns experiment tables and the nullable
recommendation-serve assignment link. `add_monitoring_schema` owns request-latency
aggregates, drift placeholders, and `monitoring_route_latency`. Table and index
changes acquire locks; rehearse on an isolated copy and retain additive schema when
rolling back application code. Other schema changes require their own explicit
migrations.

For isolated maintenance, the owned migrations remain directly runnable:

```sh
python -m src.database.migrations.add_experimentation_schema --apply
python -m src.database.migrations.add_monitoring_schema --apply
```

PostgreSQL migration tests create a temporary local cluster. Set the local binary
directory to run them; otherwise they are skipped:

```sh
M3_TEST_POSTGRES_BIN_DIR=/path/to/postgresql/bin \
  python -m unittest \
    src.database.tests.test_experiment_migration_postgres \
    src.database.tests.test_monitoring_migration_postgres -v
```

## Service Integration

The Flask API, profile worker, and Kafka consumer use the PostgreSQL interaction
functions for profiles, jobs, recommendation serves, LLM usage, stream events, and
raw course-request evidence. Kafka request rows are deduplicated by topic, partition,
and offset so a replay after a failed commit does not duplicate evidence.

## Experiment Persistence

`experiments` stores control/treatment policies, versions, traffic allocation, and
configuration. `experiment_assignments` records each user's variant, with a unique
`(experiment_id, user_id)` pair. `experiment_reports` stores report windows,
analysis versions, and JSON results.

Their interaction modules expose `create`, `get`, and bounded `list_records`
functions. Reports support exact experiment-name search with cursor pagination.
Assignments provide `get_for_user` and concurrent `get_or_create`; experiments
provide validated lifecycle transitions.

```python
page = experiment_reports.search(experiment_name="licensing-cost")
assignment = experiment_assignments.get_for_user(experiment_id=experiment_id, user_id="42")
```

The assignment UUID remains the primary key. Recommendation serves accept an
optional `experiment_assignment_id`; the referenced assignment must belong to the
served user.

Experiments default to `draft` with zero traffic allocation. The opt-in
[Experiment Manager](../experimentation/README.md) checks eligibility and persists
sticky assignments. Flask routing and recommendation API responses remain unchanged.
