"""Women's popularity boost: scoring, Treatment adapter and experiment serving."""

import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from src.database.interactions import experiment_assignments, experiments, recommendation_serves, users
from src.database.schemas import ExperimentAssignmentCreate, ExperimentCreate
from src.experimentation import women_boost
from src.experimentation.cost_reranking import RerankingUnavailable, ScoredCandidate
from src.experimentation.decisions import DecisionReason, ExperimentDecision
from src.experimentation.women_boost import (
    POLICY, BoostScores, WomenBoostConfig, build_scores, load_scores, rerank, treatment_version,
)
from src.service.api import create_app
from src.service.experiment_routing import ServingRequest, ServingResult
from src.service.recommendation_candidates import CandidatePool, LoadedModelCandidates
from src.service.store import ProfileStore
from src.service.women_boost_treatment import WomenBoostTreatmentServer
from src.tests.test_cost_aware_treatment import scoring_model


def boost_of(scores, missing=-5.0):
    return BoostScores(scores, missing, 'test-sha')


def candidates(*pairs):
    return [ScoredCandidate(movie_id, score) for movie_id, score in pairs]


def write_boost_file(directory, rows):
    path = Path(directory) / 'boost.json'
    path.write_text(json.dumps(build_scores(rows)), encoding='utf-8')
    return path


class ScoringTests(unittest.TestCase):
    def test_build_scores_uses_smoothed_log_share_of_womens_good_ratings(self):
        payload = build_scores([
            {'movie_id': 'a', 'f_good': '9'}, {'movie_id': 'b', 'f_good': '0'}, {'movie_id': 'c', 'f_good': 1},
        ])
        self.assertEqual(payload['women_good_ratings'], 10)
        self.assertAlmostEqual(payload['scores']['a'], math.log(10 / 10))
        self.assertAlmostEqual(payload['scores']['b'], math.log(1 / 10))
        self.assertAlmostEqual(payload['scores']['c'], math.log(2 / 10))
        self.assertAlmostEqual(payload['missing_score'], math.log(1 / 10))
        for bad in ([{'movie_id': 'a', 'f_good': 1}, {'movie_id': 'a', 'f_good': 2}],
                    [{'movie_id': 'a', 'f_good': -1}], [{'movie_id': 'a', 'f_good': 0}], []):
            with self.subTest(rows=bad), self.assertRaises(ValueError):
                build_scores(bad)

    def test_rerank_adds_weighted_boost_and_keeps_order_on_ties(self):
        pool = candidates(('a', 1.0), ('b', 0.9), ('c', 0.8), ('d', 0.7))
        boost = boost_of({'d': 0.0, 'a': -5.0, 'b': -5.0, 'c': -5.0})
        config = WomenBoostConfig(Decimal('0.2'), 20)
        self.assertEqual(rerank(pool, boost, k=2, config=config), ('d', 'a'))
        self.assertEqual(rerank(pool, boost, k=4, config=WomenBoostConfig(Decimal('0'), 20)), ('a', 'b', 'c', 'd'))
        tied = candidates(('x', 0.5), ('y', 0.5), ('z', 0.5))
        self.assertEqual(rerank(tied, boost_of({}), k=3, config=config), ('x', 'y', 'z'))

    def test_rerank_drops_excluded_duplicate_nonfinite_and_bounds_the_pool(self):
        pool = candidates(('a', 1.0), ('a', 0.9), ('b', math.inf), ('c', 0.8), ('d', 0.7), ('e', 0.6))
        boost = boost_of({'e': 10.0})
        config = WomenBoostConfig(Decimal('1'), 20)
        self.assertEqual(rerank(pool, boost, k=3, config=config, exclude_movie_ids={'c'}), ('e', 'a', 'd'))
        long_pool = [ScoredCandidate(f'm{i}', 1 - i / 100) for i in range(30)]
        boosted_outside_pool = boost_of({'m25': 100.0})
        self.assertNotIn('m25', rerank(long_pool, boosted_outside_pool, k=20, config=WomenBoostConfig('1', 20)))
        with self.assertRaises(RerankingUnavailable):
            rerank(candidates(('a', 1.0)), boost, k=2, config=config)

    def test_config_validation(self):
        self.assertEqual(WomenBoostConfig('0.2').weight, Decimal('0.2'))
        for kwargs in ({'weight': -1}, {'weight': Decimal('NaN')}, {'weight': True}, {'weight': 0.2},
                       {'pool_size': 19}, {'pool_size': 201}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                WomenBoostConfig(**kwargs)

    def test_version_identifies_model_weight_pool_and_boost_file(self):
        boost = boost_of({})
        base = treatment_version('v1', WomenBoostConfig(), boost)
        self.assertTrue(base.startswith('women-popularity-boost-v1-'))
        self.assertEqual(base, treatment_version('v1', WomenBoostConfig('0.20'), boost))
        for other in (treatment_version('v2', WomenBoostConfig(), boost),
                      treatment_version('v1', WomenBoostConfig('0.3'), boost),
                      treatment_version('v1', WomenBoostConfig(pool_size=50), boost),
                      treatment_version('v1', WomenBoostConfig(), BoostScores({}, -5.0, 'other-sha'))):
            self.assertNotEqual(base, other)

    def test_shipped_boost_file_loads_and_cli_prints_matching_version(self):
        shipped = load_scores()
        self.assertGreater(len(shipped.scores), 2000)
        self.assertLess(shipped.missing_score, min(shipped.scores.values()) + 1e-9)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(women_boost.main(['version', '--model-version', 'v1']), 0)
        self.assertEqual(output.getvalue().strip(), treatment_version('v1', WomenBoostConfig(), shipped))

    def test_boost_file_from_another_algorithm_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'boost.json'
            path.write_text(json.dumps({'algorithm': 'other', 'scores': {'a': 0}, 'missing_score': -1}))
            with self.assertRaises(ValueError):
                load_scores(path)


def decision(variant='treatment', policy=POLICY, version=None):
    return ExperimentDecision(experiment_id=uuid4(), reason=DecisionReason.ASSIGNED, assignment_id=uuid4(),
                              variant=variant, policy=policy, version=version)


class TreatmentServerTests(unittest.TestCase):
    def server(self, route='popularity_fallback'):
        pool = CandidatePool(tuple(ScoredCandidate(f'm{i}', 1 - i / 100) for i in range(30)), route)
        return WomenBoostTreatmentServer(lambda request, limit: pool, 'model-v1',
                                         WomenBoostConfig('1', 20), boost_of({'m15': 10.0, 'm25': 10.0}))

    def request(self, gender='F'):
        return ServingRequest('u', frozenset({'m1'}), k=20, age_bracket='adult', gender=gender)

    def test_woman_on_popularity_route_gets_boosted_list(self):
        server = self.server()
        result = server(self.request(), decision(version=server.policy_version))
        self.assertEqual(result.recommendations[0], 'm15')
        self.assertNotIn('m25', result.recommendations)  # Outside the 20-movie pool.
        self.assertNotIn('m1', result.recommendations)
        self.assertEqual(len(result.recommendations), 20)
        self.assertEqual((result.model_route, result.underlying_route, result.policy, result.fulfilled),
                         ('women_boost:popularity_fallback', 'popularity_fallback', POLICY, True))
        self.assertEqual(result.policy_version, server.policy_version)

    def test_everyone_and_everything_else_is_declined(self):
        server = self.server()
        good = decision(version=server.policy_version)
        cases = {
            'man': (server, self.request('M'), good),
            'unknown gender': (server, self.request(None), good),
            'personalized route': (self.server('llm_content'), self.request(), good),
            'control variant': (server, self.request(), decision('control', version=server.policy_version)),
            'other policy': (server, self.request(), decision(policy='cost_aware_rerank', version=server.policy_version)),
            'other version': (server, self.request(), decision(version='stale')),
        }
        for name, (srv, request, assignment) in cases.items():
            with self.subTest(name), self.assertRaises(RerankingUnavailable):
                srv(request, assignment)

    def passthrough_server(self, normal_route, version='model-v1', sha=None):
        normal = ServingResult(tuple(f'n{i}' for i in range(20)), version, normal_route, 'legacy+age_filter_v1',
                               fulfilled=True, model_sha256=sha)
        pool = CandidatePool(tuple(ScoredCandidate(f'm{i}', 1 - i / 100) for i in range(30)), 'popularity_fallback')
        return WomenBoostTreatmentServer(lambda request, limit: pool, 'model-v1', WomenBoostConfig('1', 20),
                                         boost_of({'m15': 10.0}), passthrough=lambda: normal)

    def test_woman_on_personalized_route_gets_normal_list_as_fulfilled_treatment(self):
        server = self.passthrough_server('llm_content')
        result = server(self.request(), decision(version=server.policy_version))
        self.assertEqual(result.recommendations, tuple(f'n{i}' for i in range(20)))
        self.assertEqual((result.model_route, result.underlying_route, result.policy, result.fulfilled),
                         ('women_boost_passthrough:llm_content', 'llm_content', POLICY, True))
        self.assertEqual(result.policy_version, server.policy_version)

    def test_passthrough_still_boosts_popularity_and_declines_others(self):
        server = self.passthrough_server('popularity_fallback')
        result = server(self.request(), decision(version=server.policy_version))
        self.assertEqual((result.recommendations[0], result.model_route), ('m15', 'women_boost:popularity_fallback'))
        for name, srv, request in (('man', server, self.request('M')),
                                   ('other model', self.passthrough_server('llm_content', version='model-v2'), self.request())):
            with self.subTest(name), self.assertRaises(RerankingUnavailable):
                srv(request, decision(version=srv.policy_version))


GENDERS = {'2001': 'F', '2002': 'M', '2003': None, '2004': 'F'}


def gender_lookup(user_id):
    record = {'age': 30}
    if GENDERS.get(user_id):
        record['gender'] = GENDERS[user_id]
    return record


class WomenBoostServingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        event.listen(self.engine, 'connect', lambda connection, _: connection.execute('PRAGMA foreign_keys=ON'))
        SQLModel.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        engine_patch = patch('src.database.database.get_engine', return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.model = scoring_model()
        # movie-40 is far down the popularity order but is the women's favorite.
        rows = [{'movie_id': f'movie-{i}', 'f_good': 1000 if i == 40 else 1} for i in range(60)]
        self.boost_path = write_boost_file(directory.name, rows)
        self.store = ProfileStore()
        self.version = treatment_version('trained-model-v1', WomenBoostConfig(), load_scores(self.boost_path))
        now = datetime.now(UTC)
        self.experiment = experiments.create(ExperimentCreate(
            name='women-boost', status='running', starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1), traffic_allocation='1', treatment_allocation='1',
            control_policy='legacy+age_filter_v1', control_version='trained-model-v1',
            treatment_policy=POLICY, treatment_version=self.version))

    def app(self, **config):
        settings = dict(TESTING=True, EXPERIMENTS_ENABLED=True, EXPERIMENT_ID=str(self.experiment.experiment_id),
                        EXPERIMENT_TREATMENT='women_popularity_boost', WOMEN_BOOST_PATH=str(self.boost_path))
        settings.update(config)
        return create_app(user_lookup=gender_lookup, model=self.model, profile_store=self.store, config=settings)

    def serve(self, user, app=None):
        users.create_missing_many([{'user_id': user}])  # Existing stub row: not a brand-new user.
        response = (app or self.app()).test_client().get('/recommend/' + user)
        self.assertEqual(response.status_code, 200)
        ids = response.get_data(as_text=True).split(',')
        self.assertEqual(len(ids), 20)
        record, = recommendation_serves.search(user_id=user).records
        return ids, record

    def assignment(self, user):
        return experiment_assignments.get_for_user(experiment_id=self.experiment.experiment_id, user_id=user)

    def serve_reserved_women_boost_with_cost_override(self, gender):
        user_id = '2001'
        users.create(user_id=user_id, age=30, gender=gender)
        reserved = experiment_assignments.create(ExperimentAssignmentCreate(
            experiment_id=self.experiment.experiment_id, user_id=user_id, variant='treatment'))
        override = experiments.create(ExperimentCreate(
            name='cost-override', status='running', starts_at=datetime.now(UTC),
            traffic_allocation='1', treatment_allocation='1',
            control_policy='legacy+age_filter_v1', control_version='trained-model-v1',
            treatment_policy='cost_aware_rerank', treatment_version='cost-treatment-v1'))
        ids, record = self.serve(user_id, self.app(
            EXPERIMENT_ID=str(override.experiment_id), EXPERIMENT_TREATMENT='cost_aware_rerank'))
        stored = self.assignment(user_id)
        self.assertEqual((stored.assignment_id, stored.variant), (reserved.assignment_id, 'treatment'))
        self.assertIsNone(experiment_assignments.get_for_user(
            experiment_id=override.experiment_id, user_id=user_id))
        return ids, record, reserved.assignment_id

    def test_cost_override_uses_baseline_when_reserved_women_boost_is_ineligible(self):
        with patch.object(WomenBoostTreatmentServer, 'for_model',
                          wraps=WomenBoostTreatmentServer.for_model) as treatment:
            ids, record, _ = self.serve_reserved_women_boost_with_cost_override('M')
        treatment.assert_not_called()
        self.assertEqual(ids, [f'movie-{i}' for i in range(20)])
        self.assertEqual(record.model_route, 'popularity_fallback')
        self.assertIsNone(record.experiment_assignment_id)

    def test_cost_override_serves_eligible_reserved_women_boost(self):
        ids, record, assignment_id = self.serve_reserved_women_boost_with_cost_override('F')
        self.assertEqual(ids[0], 'movie-40')
        self.assertEqual(record.model_route, 'women_boost:popularity_fallback')
        self.assertEqual(record.experiment_assignment_id, assignment_id)

    def test_woman_on_popularity_fallback_gets_boosted_list_with_exposure(self):
        ids, record = self.serve('2001')
        self.assertEqual(ids[0], 'movie-40')
        pool = LoadedModelCandidates(self.model, self.store)(
            ServingRequest('2001', frozenset(), age_bracket='adult', gender='F'), 100)
        self.assertEqual(tuple(ids), rerank(pool.candidates, load_scores(self.boost_path)))
        self.assertEqual(record.model_route, 'women_boost:popularity_fallback')
        self.assertEqual(record.experiment_assignment_id, self.assignment('2001').assignment_id)
        self.assertEqual(users.get('2001').gender, 'F')

    def test_men_and_unknown_gender_are_not_enrolled_and_keep_control(self):
        for user in ('2002', '2003'):
            with self.subTest(user=user):
                ids, record = self.serve(user)
                self.assertEqual(ids, [f'movie-{i}' for i in range(20)])
                self.assertEqual(record.model_route, 'popularity_fallback')
                self.assertIsNone(record.experiment_assignment_id)
                self.assertIsNone(self.assignment(user))

    def test_gender_already_in_database_is_used_without_api_lookup(self):
        users.create(user_id='2005', age=30, gender='F')
        with patch('src.tests.test_women_boost.gender_lookup', side_effect=AssertionError('no lookup')):
            ids, record = self.serve('2005')
        self.assertEqual(record.model_route, 'women_boost:popularity_fallback')
        self.assertEqual(ids[0], 'movie-40')

    def test_woman_on_personalized_route_gets_normal_list_with_exposure(self):
        self.store.save_profile('2004', 'action', 'drama')
        with self.assertNoLogs('src.service.experiment_routing', 'WARNING'):  # Not a treatment failure.
            ids, record = self.serve('2004')
        self.assertEqual(record.model_route, 'women_boost_passthrough:llm_content')
        self.assertEqual(record.experiment_assignment_id, self.assignment('2004').assignment_id)
        # Same list as Control serves the same profile.
        self.store.save_profile('2007', 'action', 'drama')
        control_ids, control_record = self.serve('2007', self.app(EXPERIMENTS_ENABLED=False))
        self.assertEqual(control_record.model_route, 'llm_content')
        self.assertEqual(ids, control_ids)

    def test_disabled_flag_serves_control_to_everyone(self):
        ids, record = self.serve('2001', self.app(EXPERIMENTS_ENABLED=False))
        self.assertEqual(ids, [f'movie-{i}' for i in range(20)])
        self.assertIsNone(self.assignment('2001'))

    def test_treatment_must_be_known_and_not_combined_with_an_injected_one(self):
        with self.assertRaises(ValueError):
            self.app(EXPERIMENT_TREATMENT='yes')
        with self.assertRaises(ValueError):
            create_app(user_lookup=gender_lookup, model=self.model, profile_store=self.store,
                       treatment_server=lambda request, decision: None,
                       config=dict(TESTING=True, EXPERIMENTS_ENABLED=True, EXPERIMENT_ID=str(self.experiment.experiment_id),
                                   EXPERIMENT_TREATMENT='women_popularity_boost', WOMEN_BOOST_PATH=str(self.boost_path)))


if __name__ == '__main__':
    unittest.main()
