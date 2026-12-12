"""Exploration must preserve the full serving safety boundary and experiment assignments."""
from unittest.mock import Mock, patch
import os

import numpy as np
import pytest

from src.service.feedback_exploration import FeedbackExplorer, POLICY


def model():
    return dict(movies=[{'movie_id': f'm{i:03d}'} for i in range(100)],
                popularity=np.arange(100, 0, -1, dtype=float), seen={'u': {25}})


def test_one_tail_slot_preserves_19_and_all_exclusions():
    original = tuple(f'm{i:03d}' for i in range(20))
    blocked = np.zeros(100, dtype=bool)
    blocked[20:23] = True
    explorer = FeedbackExplorer(True, draw=lambda n: 0)
    ranking, metadata = explorer.apply(model(), 'u', original, route='popularity_fallback',
                                       blocked=blocked, excluded={'m023', 'm024'})
    assert ranking[:19] == original[:19] and ranking[-1] == 'm026'
    assert len(set(ranking)) == 20
    assert metadata['original_last_movie_id'] == 'm019'
    assert metadata['conditional_probability'] == pytest.approx(1 / 74)
    assert metadata['policy'] == POLICY and metadata['applied']


@pytest.mark.parametrize('options, reason', [
    ({'assigned_experiment': True}, 'assigned_experiment'),
    ({'route': 'llm_content'}, 'non_popularity_route'),
    ({'route': 'collaborative_svd'}, 'non_popularity_route'),
    ({'recorded_user': False}, 'unrecorded_user'),
])
def test_non_target_requests_are_unchanged(options, reason):
    original = tuple(f'm{i:03d}' for i in range(20))
    draw = Mock(side_effect=AssertionError('Non-target request sampled a movie'))
    result, info = FeedbackExplorer(True, draw=draw).apply(model(), 'u', original,
        **({'route': 'popularity_fallback'} | options))
    assert result == original and info['reason'] == reason and not info['applied']


def test_disabled_short_and_empty_tail_leave_safe_original_unchanged():
    original = tuple(f'm{i:03d}' for i in range(20))
    for explorer, ranking, blocked, reason in [
        (FeedbackExplorer(False), original, None, 'disabled'),
        (FeedbackExplorer(True), original[:5], None, 'short_list'),
        (FeedbackExplorer(True), original, np.ones(100, dtype=bool), 'no_eligible_tail'),
    ]:
        result, info = explorer.apply(model(), 'u', ranking, route='popularity_fallback', blocked=blocked)
        assert result == ranking and info['reason'] == reason


def test_rank_20_already_in_tail_is_still_replaced_without_duplicates():
    original = tuple(f'm{i:03d}' for i in range(19)) + ('m040',)
    result, info = FeedbackExplorer(True, draw=lambda n: 0).apply(model(), 'u', original,
                                                              route='popularity_fallback')
    assert result[-1] == 'm020' and result[:19] == original[:19]
    assert info['original_last_in_head'] is False


def test_new_model_identity_recomputes_tail_and_bad_mask_is_rejected():
    explorer = FeedbackExplorer(True, draw=lambda n: 0)
    first = model()
    original = tuple(f'm{i:03d}' for i in range(20))
    _, a = explorer.apply(first, 'u', original, route='popularity_fallback')
    second = model()
    second['popularity'] = second['popularity'][::-1].copy()
    result, b = explorer.apply(second, 'u', original, route='popularity_fallback')
    assert a['applied'] and b['applied'] and result[-1] not in {f'm{i:03d}' for i in range(80, 100)}
    with pytest.raises(ValueError):
        explorer.apply(first, 'u', original, route='popularity_fallback', blocked=np.zeros(2))


@pytest.mark.skipif(os.name != 'posix', reason='Serving registry uses Linux file locking')
def test_live_api_records_actual_exploration_and_headers():
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel, Session, create_engine, select
    from src.database.models import RecommendationServe
    from src.database.interactions import users
    from src.service.age_policy import CertificationIndex
    from src.service.api import create_app
    from src.service.store import ProfileStore
    from src.tests.test_service import make_model

    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    try:
        with patch('src.database.database.get_engine', return_value=engine):
            users.create(user_id='12345', age=30)
            app = create_app(make_model(), ProfileStore(),
                {'TESTING': True, 'EXPERIMENTS_ENABLED': False, 'MODEL_VERSION': 'test',
                 'FEEDBACK_EXPLORATION_ENABLED': True},
                certification_index=CertificationIndex(lambda ids: {i: 'G' for i in ids}))
            response = app.test_client().get('/recommend/12345')
            assert response.status_code == 200 and response.headers['X-Feedback-Applied'] == 'true'
            with Session(engine) as session:
                row = session.exec(select(RecommendationServe)).one()
                assert row.feedback_metadata['applied'] is True
                assert row.recommendations[-1]['movie_id'] == row.feedback_metadata['selected_movie_id']
    finally:
        engine.dispose()
