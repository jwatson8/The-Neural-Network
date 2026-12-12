"""Audit math is descriptive and shadows are paired mechanical comparisons only."""
from copy import deepcopy

import pytest

from src.feedback_loops.audit import analyze, distribution, group_metrics, timestamp
from src.feedback_loops.compare import compare


def ref():
    return dict(model_sha256='a' * 64, catalog_ids=['a', 'b', 'c'], head_ids=['a'])


def row(user='u', ids=('a', 'b'), metadata=None, route='popularity_fallback', assignment=None):
    return dict(user_id=user, recommendations=[{'movie_id': i} for i in ids],
                serve_duration_ms=5, feedback_metadata=metadata,
                model_route=route, experiment_assignment_id=assignment)


def test_concentration_and_coverage_known_distribution():
    result = distribution({'a': 3, 'b': 1}, ref())
    assert result['hhi'] == .625
    assert result['reference_head_share'] == .75
    assert result['reference_tail_share'] == .25
    assert result['catalog_coverage'] == pytest.approx(2 / 3)
    assert distribution({}, ref())['hhi'] is None


def test_shadow_restores_only_replaced_last_slot():
    ids = tuple(f'm{i}' for i in range(19)) + ('c',)
    metadata = dict(applied=True, original_last_movie_id='a', selected_movie_id='c', reason='tail_slot')
    result = group_metrics([row(ids=ids, metadata=metadata)], ref(), {'a': 1, 'c': 2})
    assert result['actual']['reference_head_share'] == 0
    assert result['paired_unmodified_ranking']['reference_head_share'] == 1
    assert result['applied_requests'] == 1 and result['unique_exploration_titles'] == 1
    malformed = dict(metadata, selected_movie_id='not-actually-served')
    result = group_metrics([row(ids=ids, metadata=malformed)], ref(), {})
    assert result['paired_unmodified_ranking'] is None


def test_assigned_experiments_excluded_even_when_exposure_fk_is_absent():
    values = [row(), row('v', metadata={'reason': 'assigned_experiment'}),
              row('w', assignment='assignment'), row('x', route='llm_content')]
    result = analyze(values, ref(), {})
    assert result['all']['requests'] == 4
    assert result['popularity_nonexperiment']['requests'] == 1
    assert result['route:llm_content']['requests'] == 1


def report(start, end, values):
    return dict(reference=ref(), window={'start': start, 'end_exclusive': end},
        groups=analyze(values, ref(), {}), source_routes=[], observed_charges={}, evidence_limits=[])


def test_comparison_uses_equal_request_checkpoint_and_refuses_changed_reference():
    old = report('2026-12-10', '2026-12-11', [row()] * 1000)
    new = report('2026-12-11', '2026-12-12', [row(ids=('a', 'b', 'c'))] * 120)
    result = compare(old, new)
    assert result['matched_request_budget'] == 100
    assert result['matched_before_after']['catalog_coverage']['after'] == 1
    other = deepcopy(new)
    other['reference']['head_ids'] = ['b']
    with pytest.raises(ValueError):
        compare(old, other)
    other = deepcopy(new)
    other['window']['start'] = '2026-12-10'
    with pytest.raises(ValueError):
        compare(old, other)


def test_naive_windows_rejected():
    with pytest.raises(ValueError):
        timestamp('2026-12-11T12:00:00')
