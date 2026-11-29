"""Rich histories preserve preference and chronology without increasing the budget."""
from datetime import date, timedelta

import pytest
from sqlmodel import SQLModel, Session, create_engine

from src.database.models import Movie, StreamEvent, User
from src.model_updates.snapshot import capture, window, utc
from src.model_updates.user_history import compact, collect


@pytest.fixture
def engine():
    database = create_engine('sqlite://')
    SQLModel.metadata.create_all(database)
    with Session(database) as session:
        session.add_all([User(user_id='a'), User(user_id='b'), User(user_id='future')])
        session.add_all([Movie(movie_id=f'm{i}', title=f'Test movie {i}') for i in range(25)])
        session.commit()
    yield database
    database.dispose()


def test_repeated_minutes_count_once_and_later_watch_preserves_rating():
    start, _ = window(date(2026, 1, 20))
    rows = [StreamEvent(user_id='a', movie_id='m0', event_type='watch', event_time=start),
            StreamEvent(user_id='a', movie_id='m0', event_type='rating', rating=9,
                        event_time=start - timedelta(minutes=1)),
            StreamEvent(user_id='a', movie_id='m1', event_type='watch', event_time=start - timedelta(minutes=2)),
            StreamEvent(user_id='a', movie_id='m0', event_type='rating', rating=2,
                        event_time=start - timedelta(minutes=3))]
    selected = compact(rows, 2)
    assert len(selected) == 2
    assert selected[0].event_type == 'rating' and selected[0].rating == 9
    assert selected[1].movie_id == 'm1'
    assert len(compact([rows[0]] * 100, 20)) == 1


def seed_records(engine, start):
    with Session(engine) as session:
        for user in ('a', 'b'):
            # Older distinct movies lie outside the cohort seed's seven-day window.
            for index in range(15):
                session.add(StreamEvent(user_id=user, movie_id=f'm{index}', event_type='rating', rating=8,
                    event_time=start - timedelta(days=10, minutes=index),
                    stored_at=start - timedelta(days=9)))
            # Minutes on one recent movie must not replace the older preferences.
            for minute in range(12):
                session.add(StreamEvent(user_id=user, movie_id='m0', event_type='watch',
                    event_time=start - timedelta(minutes=minute + 1), stored_at=start - timedelta(seconds=1)))
            session.add(StreamEvent(user_id=user, movie_id='m23', event_type='rating', rating=1,
                event_time=start - timedelta(minutes=1), stored_at=start + timedelta(seconds=1)))
        session.add(StreamEvent(user_id='future', movie_id='m24', event_type='rating', rating=10,
            event_time=start + timedelta(minutes=1), stored_at=start + timedelta(minutes=1)))
        session.commit()


def test_rich_histories_recover_distinct_movies_and_use_only_pre_cutoff_data(engine):
    start, end = window(date(2026, 1, 20))
    seed_records(engine, start)
    snapshot = capture(engine, start, end)
    history = [row for row in snapshot['events'] if utc(row['event_time']) < start]
    assert len(history) == 30
    assert {row['user_id'] for row in history} == {'a', 'b'}
    assert all(utc(row['stored_at']) < start for row in history)
    assert 'm23' not in {row['movie_id'] for row in history}
    assert snapshot['sampling']['training_history']['users_with_at_least_10_movies'] == 2
    # Drift uses actual raw traffic, not a transformed near-all-rating training sample.
    assert len(snapshot['drift_baseline']['events']) == 24
    assert all(row == {'event_type': 'watch'} for row in snapshot['drift_baseline']['events'])
    assert snapshot['drift_baseline']['ratings'] == []


def test_same_cohort_and_budget_and_common_exclusions_are_preserved(engine):
    start, end = window(date(2026, 1, 20))
    seed_records(engine, start)
    snapshot = capture(engine, start, end, event_limit=10, history_user_limit=1, history_movie_limit=20)
    first = snapshot['sampling']['training_history']
    assert first['selected_users'] == 1
    assert first['retained_interactions'] == 10
    assert first['movie_limit'] == 10
    history = [row for row in snapshot['events'] if utc(row['event_time']) < start]
    assert len({row['user_id'] for row in history}) == 1
    assert len({row['movie_id'] for row in history}) == 10
    # The seed's raw event ordering can tie; compare under a larger seed to include both users.
    snapshot = capture(engine, start, end, history_user_limit=1)
    assert snapshot['history_exclusions'] == {'a': ['m0'], 'b': ['m0']}
    rerun = capture(engine, start, end, history_user_limit=1)
    assert [row['event_id'] for row in snapshot['events']] == [row['event_id'] for row in rerun['events']]


def test_raw_scan_cap_is_explicit_and_heldout_users_never_select_training_cohort(engine):
    start, end = window(date(2026, 1, 20))
    seed_records(engine, start)
    snapshot = capture(engine, start, end, history_scan_limit=3)
    assert snapshot['sampling']['training_history']['users_with_capped_scan'] == 2
    assert snapshot['sampling']['training_history']['raw_rows_scanned'] == 6
    history = [row for row in snapshot['events'] if utc(row['event_time']) < start]
    assert len(history) == 2 and all(row['movie_id'] == 'm0' for row in history)
    assert 'future' not in {row['user_id'] for row in history}


def test_history_limits_fail_closed(engine):
    start, _ = window(date(2026, 1, 20))
    with Session(engine) as session:
        with pytest.raises(ValueError, match='History limits'):
            collect(session, [], start, budget=0)
