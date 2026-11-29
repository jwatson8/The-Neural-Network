"""Regression checks for the real empty-day bug and guarded coverage promotion."""
import copy
import csv
from datetime import date, timedelta
import gzip
import json
from unittest.mock import patch

import joblib
import numpy as np
import pytest
from sqlmodel import SQLModel, Session, create_engine

from src.database.models import Movie, StreamEvent, User
from src.model.recommender import fit
from src.model_updates.daily import digest, run
from src.model_updates.evaluation import compare, coverage
from src.model_updates.policy import rejection_reasons
from src.model_updates.snapshot import capture, utc, window


@pytest.fixture
def database():
    engine = create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(User(user_id='u'))
        session.add(Movie(movie_id='m', title='Test movie'))
        session.commit()
    yield engine
    engine.dispose()


def test_next_day_traffic_cannot_evict_heldout_day(database):
    start, end = window(date(2026, 1, 1))
    with Session(database) as session:
        for minute in range(1, 6):
            session.add(StreamEvent(user_id='u', movie_id='m', event_type='rating', rating=8,
                                    event_time=start + timedelta(minutes=minute)))
            session.add(StreamEvent(user_id='u', movie_id='m', event_type='watch',
                                    event_time=end + timedelta(minutes=minute)))
        session.add(StreamEvent(user_id='u', movie_id='m', event_type='watch',
                                event_time=end + timedelta(hours=1)))
        session.commit()
    snapshot = capture(database, start, end, event_limit=2)
    day_rows = [e for e in snapshot['events'] if start <= utc(e['event_time']) < end]
    tail_rows = [e for e in snapshot['events'] if end <= utc(e['event_time']) < end + timedelta(hours=1)]
    assert len(day_rows) == 2
    assert len(tail_rows) == 2
    assert all(e['event_type'] == 'rating' for e in day_rows)
    assert snapshot['sampling']['event_partitions']['heldout']['capped']
    assert snapshot['sampling']['event_partitions']['attribution_tail']['capped']
    assert len({e['event_id'] for e in snapshot['events']}) == 4


def test_late_history_is_filtered_before_the_sampling_limit(database):
    start, end = window(date(2026, 1, 3))
    with Session(database) as session:
        for minute in (30, 40):
            session.add(StreamEvent(user_id='u', movie_id='m', event_type='watch',
                event_time=start - timedelta(minutes=minute), stored_at=start - timedelta(minutes=5)))
        for minute in (1, 2, 3):
            session.add(StreamEvent(user_id='u', movie_id='m', event_type='watch',
                event_time=start - timedelta(minutes=minute), stored_at=start + timedelta(minutes=1)))
        session.commit()
    snapshot = capture(database, start, end, event_limit=2)
    assert len(snapshot['events']) == 1  # The two eligible minutes belong to the same movie.
    assert all(utc(e['stored_at']) < start for e in snapshot['events'])
    assert snapshot['sampling']['event_partitions']['history_seed'] == {'retained': 2, 'capped': False}
    assert snapshot['sampling']['event_partitions']['history'] == {'retained': 1, 'capped': False}


def coverage_comparison():
    users = [f'u{i}' for i in range(120)]
    movies = [{'movie_id': f'm{i}'} for i in range(30)]
    popularity = np.arange(30, 0, -1, dtype=float)
    champion = dict(movies=movies, ui={}, seen={}, popularity=popularity)
    candidate = dict(movies=movies, ui={u: i for i, u in enumerate(users)},
        seen={u: set(range(20, 30)) for u in users}, popularity=popularity,
        user_factors=np.ones((120, 1)), movie_factors=popularity.reshape(1, -1))
    events = [dict(user_id=u, movie_id='m0', event_type='rating', rating=8) for u in users]
    return compare(champion, candidate, [], events, []), champion, candidate, users


def test_equal_rank_quality_can_promote_proven_svd_coverage_gain():
    comparison, _, _, _ = coverage_comparison()
    assert comparison['paired_delta_lower_95'] == 0
    assert comparison['coverage']['champion_svd_fraction'] == 0
    assert comparison['coverage']['candidate_svd_fraction'] == 1
    assert comparison['coverage']['svd_gain_lower_95'] == 1
    assert comparison['catalog_coverage']['candidate'] == pytest.approx(20 / 30)
    assert rejection_reasons(comparison, {k: {'status': 'no_drift'} for k in ('events', 'ratings')}) == []


@pytest.mark.parametrize('problem', ['accuracy_loss', 'uncertain_gain', 'no_gain', 'small_cohort',
                                    'zero_quality', 'drift', 'latency', 'missing_coverage'])
def test_coverage_cannot_bypass_quality_data_or_latency_guards(problem):
    comparison, _, _, _ = coverage_comparison()
    drift = {k: {'status': 'no_drift'} for k in ('events', 'ratings')}
    if problem == 'accuracy_loss':
        comparison['paired_delta_lower_95'] = -.005001
    elif problem == 'uncertain_gain':
        comparison['coverage']['svd_gain_lower_95'] = 0
    elif problem == 'no_gain':
        comparison['coverage']['candidate_svd_fraction'] = 0
    elif problem == 'small_cohort':
        comparison['coverage']['users'] = 99
    elif problem == 'zero_quality':
        comparison['groups']['all']['candidate']['ndcg_at_20'] = 0
    elif problem == 'drift':
        drift['ratings']['status'] = 'insufficient_data'
    elif problem == 'latency':
        comparison['candidate_p95_ms'] = 600
    else:
        comparison.pop('coverage')
    assert rejection_reasons(comparison, drift)


@pytest.mark.parametrize('lower', [-.005, -.0033, 0])
def test_approved_noninferiority_margin_requires_proven_full_cohort_gain(lower):
    comparison, _, _, _ = coverage_comparison()
    comparison['paired_delta_lower_95'] = lower
    drift = {k: {'status': 'no_drift'} for k in ('events', 'ratings')}
    assert rejection_reasons(comparison, drift) == []
    no_gain = copy.deepcopy(comparison)
    no_gain['coverage']['svd_gain_lower_95'] = 0
    assert rejection_reasons(no_gain, drift)
    partial = copy.deepcopy(comparison)
    partial['coverage']['users'] = 100
    assert rejection_reasons(partial, drift)


@pytest.mark.parametrize('lower', [-.005001, float('nan'), float('-inf'), None])
def test_coverage_gain_never_overrides_excess_or_missing_ranking_loss(lower):
    comparison, _, _, _ = coverage_comparison()
    comparison['paired_delta_lower_95'] = lower
    assert rejection_reasons(comparison, {k: {'status': 'no_drift'} for k in ('events', 'ratings')})


def test_coverage_uses_identical_deterministic_active_user_cohort():
    _, champion, candidate, users = coverage_comparison()
    assert coverage(champion, candidate, users, max_users=50) == coverage(
        champion, candidate, list(reversed(users)), max_users=50)
    result = compare(champion, candidate, [], [], [], active_users=users)
    assert result['groups']['all']['users'] == 0
    assert result['coverage']['users'] == 120
    assert rejection_reasons(result, {k: {'status': 'no_drift'} for k in ('events', 'ratings')})


def test_all_active_users_are_measured_above_the_previous_sampling_cap():
    users = [f'active-{index}' for index in range(6000)]
    old = dict(ui={}, seen={})
    new = dict(ui={user: index for index, user in enumerate(users)},
               seen={user: set(range(10)) for user in users})
    measured = coverage(old, new, users)
    assert measured['users'] == measured['population_users'] == 6000
    assert measured['candidate_svd_fraction'] == measured['svd_gain_lower_95'] == 1
    assert measured['champion_svd_fraction'] == 0


def test_partial_coverage_sample_cannot_authorize_an_accuracy_tie():
    comparison, _, _, _ = coverage_comparison()
    comparison['coverage']['users'] = 100
    assert rejection_reasons(comparison, {k: {'status': 'no_drift'} for k in ('events', 'ratings')})


def test_evaluate_archives_incomplete_report_and_never_switches_model(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    users = [{'user_id': '1'}, {'user_id': '2'}]
    movies = [{'movie_id': str(i), 'title': f'Test title {i}'} for i in range(3)]
    events = [dict(timestamp='2026-01-01T00:00:00Z', user_id=u, movie_id=m,
                   event_type='rating', rating=8) for u, m in [('1', '0'), ('2', '1')]]
    for name, rows in [('users', users), ('movies', movies), ('events', events)]:
        with gzip.open(data / f'{name}.csv.gz', 'wt', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    model = fit(events, users, movies)
    model['update_metadata'] = dict(version='baseline', training_end_exclusive='2026-01-02T00:00:00Z')
    joblib.dump(model, tmp_path / 'model.joblib')
    before = digest(tmp_path / 'model.joblib')
    day = date(2026, 1, 3)
    snapshot = dict(users=users, movies=movies, events=[], serves=[], usage=[], profiles=[])
    old = run(day, tmp_path, data, snapshot)
    assert old['status'] == 'insufficient_data'
    snapshot['events'] = [dict(user_id='1', movie_id='2', event_type='rating', rating=9,
        event_time='2026-01-03T12:00:00Z', stored_at='2026-01-03T12:00:01Z')]
    assert run(day, tmp_path, data, snapshot) == old  # No silent reevaluation.
    with patch('src.model_updates.daily.log_drift_result'):
        result = run(day, tmp_path, data, snapshot, retry_incomplete=True)
    assert result['counts']['fresh_day_events'] == 1
    assert 'comparison' in result
    assert digest(tmp_path / 'model.joblib') == before
    archived = list((tmp_path / 'incomplete-attempts').glob('*/report.json'))
    assert len(archived) == 1
    assert json.loads(archived[0].read_text()) == old
    assert not (tmp_path / 'model-activation.json').exists()
    assert run(day, tmp_path, data, {}, retry_incomplete=True) == result
    with patch('src.model_updates.daily.log_drift_result'):
        fresh = run(day, tmp_path, data, snapshot, retry_retained=True)
    retained = list((tmp_path / 'retained-attempts').glob('*/report.json'))
    assert len(retained) == 1 and json.loads(retained[0].read_text()) == result
    assert fresh['attempt_id'] != result['attempt_id']
    assert fresh['policy_parameters'] == {'max_ndcg_loss_with_coverage': .005}
    assert digest(tmp_path / 'model.joblib') == before
    from src.model_updates.daily import load_replay
    saved, provenance = load_replay(tmp_path, day)
    assert saved == snapshot
    assert provenance['attempt_id'] == fresh['attempt_id']
    with patch('src.model_updates.daily.capture', side_effect=AssertionError('Replay queried PostgreSQL')), \
         patch('src.model_updates.daily.log_drift_result'):
        replayed = run(day, tmp_path, data, snapshot=saved, retry_retained=True, replayed_from=provenance)
    assert replayed['replayed_from'] == provenance
    assert digest(tmp_path / 'model.joblib') == before
    (tmp_path / 'promotion-pending.json').write_text('{}')
    with pytest.raises(ValueError, match='promotion transaction'):
        run(day, tmp_path, data, snapshot, retry_retained=True)
