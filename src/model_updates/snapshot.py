"""Freeze database inputs in one transaction; never query production during evaluation."""
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlmodel import Session, select

from src.database.models import (StreamEvent, User, Movie, RecommendationServe,
                                 LLMUsage, ColdStartProfile, LicensingCost, MonitoringRun)
from src.database.schemas import StreamEventCreate
from src.model_updates.user_history import collect


def utc(value):
    value = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else value
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)  # Existing database schema defines naive times as UTC.
    return value.astimezone(UTC)


def window(day):
    zone = ZoneInfo('America/New_York')
    start = datetime.combine(day, time(), zone)
    end = datetime.combine(day + timedelta(days=1), time(), zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def capture(engine, start, end, limit=500000, event_limit=100000, telemetry_limit=20000,
            tail_limit=20000, history_user_limit=5000, history_movie_limit=20,
            history_scan_limit=3000):
    """One consistent PostgreSQL snapshot, including a 60-minute attribution tail.

    Choose a bounded training cohort from a seven-day pre-cutoff seed, then read
    richer per-user histories. Held-out labels and attribution tail have separate
    budgets. Raw seed distributions and common history exclusions are retained
    separately: compaction must not change drift proportions or hide seen items.
    User/profile metadata is restricted to selected interactions, not all accounts.
    SQLite is supported for offline integration tests.
    """
    with Session(engine) as session:
        if engine.dialect.name == 'postgresql':
            session.exec(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        if event_limit < 1 or telemetry_limit < 1 or tail_limit < 1:
            raise ValueError('Snapshot limits must be positive')
        history_start = start - timedelta(days=7)
        snapshot = {'events': []}
        sampling = dict(policy='bounded-user-histories-v3',
                        cohort_seed_start=history_start.isoformat(), event_limit_per_partition=event_limit,
                        attribution_tail_limit=min(tail_limit, event_limit),
                        history_requires_stored_before=start.isoformat(),
                        telemetry_limit=telemetry_limit, selection='newest first by timestamp then primary key',
                        event_partitions={}, telemetry={})
        seed = []
        windows = [('history_seed', history_start, start, event_limit),
                   ('heldout', start, end, event_limit),
                   ('attribution_tail', end, end + timedelta(hours=1), min(tail_limit, event_limit))]
        for name, first, last, cap in windows:
            query = select(StreamEvent).where(StreamEvent.event_time >= first, StreamEvent.event_time < last)
            if name == 'history_seed':
                query = query.where(StreamEvent.stored_at < start)
            query = query.order_by(StreamEvent.event_time.desc(), StreamEvent.event_id.desc())
            rows = session.exec(query.limit(min(cap, limit) + 1)).all()
            if len(rows) > limit:
                raise ValueError('events exceeds configured hard limit')
            sampling['event_partitions'][name] = dict(retained=min(len(rows), cap), capped=len(rows) > cap)
            if name == 'history_seed':
                seed = rows[:cap]
            else:
                snapshot['events'].extend(row.model_dump(mode='json') for row in rows[:cap])
        # Store only the fields needed to repeat these raw-distribution checks.
        snapshot['drift_baseline'] = dict(
            events=[{'event_type': row.event_type} for row in seed],
            ratings=[{'rating': row.rating} for row in seed if row.event_type == 'rating'])
        excluded = {}
        for row in seed:
            if row.movie_id:
                excluded.setdefault(row.user_id, set()).add(row.movie_id)
        snapshot['history_exclusions'] = {user: sorted(movies) for user, movies in excluded.items()}
        history, history_metadata = collect(session, seed, start, min(event_limit, limit),
            user_limit=history_user_limit, movie_limit=history_movie_limit, scan_limit=history_scan_limit)
        sampling['training_history'] = history_metadata
        sampling['event_partitions']['history'] = dict(retained=len(history), capped=bool(
            sampling['event_partitions']['history_seed']['capped']
            or history_metadata['selected_users'] < history_metadata['cohort_population_users']
            or history_metadata['users_with_capped_scan'] or history_metadata['users_filling_movie_budget']))
        snapshot['events'] = history + snapshot['events']
        del seed
        user_ids = sorted({row['user_id'] for row in snapshot['events']})
        snapshot['users'], snapshot['profiles'] = [], []
        # Bound SQL parameter counts as well as Python memory.
        for offset in range(0, len(user_ids), 1000):
            batch = user_ids[offset:offset + 1000]
            snapshot['users'].extend(row.model_dump(mode='json') for row in session.exec(
                select(User).where(User.user_id.in_(batch))).all())
            snapshot['profiles'].extend(row.model_dump(mode='json') for row in session.exec(
                select(ColdStartProfile).where(ColdStartProfile.user_id.in_(batch), ColdStartProfile.updated_at < start)).all())
        tables = {
            'movies': select(Movie).order_by(Movie.movie_id),
            'serves': select(RecommendationServe).where(
                RecommendationServe.served_at >= start, RecommendationServe.served_at < end)
                .order_by(RecommendationServe.served_at.desc(), RecommendationServe.request_id.desc()),
            'usage': select(LLMUsage).where(LLMUsage.occurred_at >= start, LLMUsage.occurred_at < end)
                .order_by(LLMUsage.occurred_at.desc(), LLMUsage.request_id.desc()),
            'licensing_costs': select(LicensingCost).where(
                LicensingCost.charged_at >= start, LicensingCost.charged_at < end)
                .order_by(LicensingCost.charged_at.desc(), LicensingCost.licensing_cost_id.desc()),
            'monitoring_runs': select(MonitoringRun).where(
                MonitoringRun.window_start >= start, MonitoringRun.window_end <= end)
                .order_by(MonitoringRun.window_start, MonitoringRun.run_id),
        }
        for name, query in tables.items():
            cap = limit if name == 'movies' else min(telemetry_limit, limit)
            rows = session.exec(query.limit(cap + 1)).all()
            if len(rows) > limit:
                raise ValueError(f'{name} exceeds snapshot row limit; increase resources/limit explicitly')
            sampling['telemetry'][name] = dict(retained=min(len(rows), cap), capped=len(rows) > cap)
            snapshot[name] = [row.model_dump(mode='json') for row in rows[:cap]]
        snapshot['sampling'] = sampling
        snapshot['captured_at'] = datetime.now(UTC).isoformat()
        return snapshot


def normalize_events(rows):
    """Validate and deduplicate interactions; normalize chronology before SVD fitting."""
    output = {}
    fields = ('user_id', 'event_type', 'movie_id', 'rating', 'minute_index')
    for row in rows:
        payload = {key: row[key] for key in fields if key in row}
        payload['event_time'] = row.get('event_time', row.get('timestamp'))
        event = StreamEventCreate.model_validate(payload)
        normalized = dict(timestamp=utc(event.event_time).isoformat(), user_id=event.user_id,
                          movie_id=event.movie_id or '', event_type=event.event_type,
                          rating=event.rating, minute_index=event.minute_index)
        key = tuple(normalized.values())
        output[key] = normalized
    return sorted(output.values(), key=lambda row: (row['timestamp'], row['user_id'], row['movie_id'], row['event_type']))
