"""Age-based content filtering across every serving route."""

import io
import json
import socket
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import numpy as np
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from src.database.interactions import movies, users
from src.service import age_policy
from src.service.age_policy import ADULT, TEEN, UNDER_13, CertificationIndex, age_bracket
from src.service.api import create_app
from src.service.experiment_routing import ServingRequest
from src.service.recommendation_candidates import LoadedModelCandidates
from src.service.store import ProfileStore
from src.service.user_lookup import UserNotFoundError, fetch_user, resolve_age
from src.tests.test_service import make_model

# make_model() has movie-0 .. movie-21; certifications cycle through every case.
CYCLE = ('R', 'PG-13', 'PG', 'G', None)
CERTS = {f'movie-{index}': CYCLE[index % len(CYCLE)] for index in range(22)}
ALLOWED = {
    UNDER_13: {movie for movie, cert in CERTS.items() if cert in ('G', 'PG')},
    TEEN: {movie for movie, cert in CERTS.items() if cert in ('G', 'PG', 'PG-13')},
}


def lookup_age(age):
    return Mock(return_value={'age': age})


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool)
        SQLModel.metadata.create_all(self.engine)
        engine_patch = patch('src.database.database.get_engine', return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.addCleanup(self.engine.dispose)


class AgeBracketTests(unittest.TestCase):
    def test_brackets_and_unknown_age_is_strictest(self):
        for age, expected in ((None, UNDER_13), (0, UNDER_13), (12, UNDER_13), (13, TEEN),
                              (17, TEEN), (18, ADULT), (70, ADULT)):
            with self.subTest(age=age):
                self.assertEqual(age_bracket(age), expected)


class CertificationIndexTests(unittest.TestCase):
    def setUp(self):
        self.model = make_model()
        self.reader = Mock(return_value=CERTS)
        self.now = [0.0]
        self.index = CertificationIndex(self.reader, ttl_seconds=60, clock=lambda: self.now[0])

    def blocked_ids(self, bracket):
        mask = self.index.blocked(self.model, bracket)
        return {self.model['movies'][i]['movie_id'] for i in np.flatnonzero(mask)}

    def test_minor_brackets_block_everything_not_allowed_including_unrated(self):
        everything = set(CERTS)
        self.assertEqual(self.blocked_ids(UNDER_13), everything - ALLOWED[UNDER_13])
        self.assertEqual(self.blocked_ids(TEEN), everything - ALLOWED[TEEN])
        self.assertIsNone(self.index.blocked(self.model, ADULT))
        self.assertIn('movie-4', self.blocked_ids(TEEN))  # NULL certification

    def test_movies_missing_from_database_are_blocked_for_minors(self):
        self.reader.return_value = {}
        self.assertTrue(self.index.blocked(self.model, TEEN).all())

    def test_masks_are_cached_then_refreshed_after_ttl(self):
        self.index.blocked(self.model, UNDER_13)
        self.index.blocked(self.model, TEEN)
        self.assertEqual(self.reader.call_count, 1)
        self.now[0] = 61
        self.index.blocked(self.model, UNDER_13)
        self.assertEqual(self.reader.call_count, 2)

    def test_failed_refresh_keeps_previous_masks_but_first_load_failure_raises(self):
        first = self.blocked_ids(UNDER_13)
        self.reader.side_effect = RuntimeError('database down')
        self.now[0] = 61
        self.assertEqual(self.blocked_ids(UNDER_13), first)
        with self.assertRaises(RuntimeError):
            CertificationIndex(self.reader).blocked(self.model, UNDER_13)

    def test_unknown_bracket_is_rejected(self):
        with self.assertRaises(ValueError):
            self.index.blocked(self.model, 'child')

    def test_catalog_reads_are_batched_at_500(self):
        ids = [f'm{index}' for index in range(1201)]
        with patch.object(age_policy.movies, 'get_us_certifications',
                          side_effect=lambda batch: {movie: 'G' for movie in batch}) as reader:
            result = age_policy.read_certifications(ids)
        self.assertEqual([len(call.args[0]) for call in reader.call_args_list], [500, 500, 201])
        self.assertEqual(len(result), 1201)


class FetchUserTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict('os.environ', {'USER_LOOKUP_URL_TEMPLATE': 'http://course/user/{user_id}'})
        env.start()
        self.addCleanup(env.stop)

    def respond(self, payload):
        return patch('src.service.user_lookup.urlopen',
                     return_value=io.BytesIO(json.dumps(payload).encode()))

    def test_unwraps_user_and_passes_timeout(self):
        with self.respond({'user': {'age': 15}}) as urlopen:
            self.assertEqual(fetch_user('a b', 0.1), {'age': 15})
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 0.1)
        self.assertEqual(urlopen.call_args.args[0].full_url, 'http://course/user/a%20b')

    def test_slowly_streamed_body_hits_overall_deadline(self):
        class Dribble(io.BytesIO):
            def read1(self, size=-1):
                clock[0] += 0.03  # each byte arrives 30 ms after the last
                return super().read1(1)
        clock = [0.0]
        with patch('src.service.user_lookup.urlopen', return_value=Dribble(b'{"age": 30}')), \
                patch('src.service.user_lookup.time.monotonic', side_effect=lambda: clock[0]), \
                self.assertRaises(TimeoutError):
            fetch_user('slow', 0.1)

    def test_missing_user_responses(self):
        not_found = HTTPError('url', 404, 'Not Found', {}, io.BytesIO(b''))
        bad_request = HTTPError('url', 400, 'Bad', {}, io.BytesIO(b'{"message": "user not found"}'))
        for error in (not_found, bad_request):
            with self.subTest(code=error.code), \
                    patch('src.service.user_lookup.urlopen', side_effect=error), \
                    self.assertRaises(UserNotFoundError):
                fetch_user('3001', 0.1)
        with self.respond({}), self.assertRaises(UserNotFoundError):
            fetch_user('3001', 0.1)


class ResolveAgeTests(DatabaseTestCase):
    def test_saved_age_skips_the_api(self):
        users.create(user_id='known', age=15)
        lookup = Mock()
        result = resolve_age('known', lookup=lookup)
        self.assertEqual((result.age, result.source), (15, 'db'))
        lookup.assert_not_called()

    def test_stub_user_is_looked_up_and_every_field_is_saved(self):
        users.create(user_id='3004')
        record = {'user_id': 'stub', 'age': '16', 'occupation': 'student', 'gender': 'F',
                  'self_description_likes': 'space', 'self_description_dislikes': 'gore'}
        result = resolve_age('3004', lookup=Mock(return_value=record))
        self.assertEqual((result.age, result.source), (16, 'api'))
        saved = users.get('3004')
        self.assertEqual((saved.age, saved.occupation, saved.gender, saved.self_description_likes,
                          saved.self_description_dislikes), (16, 'student', 'F', 'space', 'gore'))

    def test_new_user_skips_database_read(self):
        users.create(user_id='1010')
        with patch('src.service.user_lookup.users.get') as get:
            result = resolve_age('1010', known_absent=True, lookup=lookup_age(30))
        get.assert_not_called()
        self.assertEqual(result.age, 30)

    def test_invalid_descriptive_field_still_saves_age_and_other_fields(self):
        users.create(user_id='3002')
        resolve_age('3002', lookup=Mock(return_value={'age': 40, 'gender': 'x' * 51,
                                                      'occupation': 'nurse'}))
        saved = users.get('3002')
        self.assertEqual((saved.age, saved.gender, saved.occupation), (40, None, 'nurse'))

    def test_failures_return_unknown_age(self):
        users.create(user_id='3005')
        cases = {
            'not_found': UserNotFoundError(),
            'timeout': socket.timeout(),
            'error': RuntimeError('boom'),
        }
        for source, error in cases.items():
            with self.subTest(source=source):
                result = resolve_age('3005', lookup=Mock(side_effect=error))
                self.assertEqual((result.age, result.source), (None, source))
        url_timeout = resolve_age('3005', lookup=Mock(side_effect=URLError(TimeoutError())))
        self.assertEqual(url_timeout.source, 'timeout')
        for payload, source in (({'age': None}, 'api_no_age'), ({'age': -3}, 'api_no_age'),
                                ({'age': True}, 'api_no_age')):
            with self.subTest(payload=payload):
                self.assertEqual(resolve_age('3005', lookup=Mock(return_value=payload)).source, source)
        self.assertIsNone(users.get('3005').age)

    def test_unconfigured_lookup_is_reported(self):
        users.create(user_id='3005')
        with patch.dict('os.environ', {'USER_LOOKUP_URL_TEMPLATE': ''}):
            self.assertEqual(resolve_age('3005').source, 'unconfigured')


class AgeFilteredServingTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        movies.create_missing_many([{'movie_id': movie, 'title': movie, 'us_certification': cert}
                                    for movie, cert in CERTS.items()])
        self.store = ProfileStore()
        self.model = make_model()
        self.index = CertificationIndex()
        audit = patch('src.service.api.recommendation_serves.create')
        self.serve_record = audit.start()
        self.addCleanup(audit.stop)

    def get(self, user_id, lookup):
        app = create_app(model=self.model, profile_store=self.store, user_lookup=lookup,
                         certification_index=self.index, config={'TESTING': True})
        with self.assertLogs('src.service.api', 'INFO') as logs:
            response = app.test_client().get('/recommend/' + user_id)
        self.assertEqual(response.status_code, 200)
        self.log = next(line for line in logs.output if 'recommendation user_id=' in line)
        return set(response.get_data(as_text=True).split(','))

    def route(self):
        return self.serve_record.call_args.kwargs['model_route']

    def test_new_user_popularity_is_filtered_by_age(self):
        for age, allowed in ((9, ALLOWED[UNDER_13]), (15, ALLOWED[TEEN])):
            with self.subTest(age=age):
                ids = self.get(f'60{age}', lookup_age(age))
                self.assertEqual(self.route(), 'popularity_fallback')
                self.assertLessEqual(ids, allowed)
                self.assertIn(f'age_source=api age_bracket={age_bracket(age)}', self.log)
                self.assertEqual(users.get(f'60{age}').age, age)

    def test_malformed_user_id_is_served_kid_safe_without_any_writes(self):
        for user_id in ('Jl4zsTrR6', '007', '0', '78%208633', '-5', '1.5'):
            with self.subTest(user_id=user_id):
                self.serve_record.reset_mock()
                lookup = lookup_age(35)
                ids = self.get(user_id, lookup)
                lookup.assert_not_called()
                self.assertLessEqual(ids, ALLOWED[UNDER_13])
                self.assertIn('age_source=invalid_id age_bracket=under_13', self.log)
                self.serve_record.assert_not_called()
        self.assertEqual(users.list_records(), [])
        self.assertIsNone(self.store.claim_next())

    def test_adult_sees_r_rated_and_unrated_movies(self):
        ids = self.get('3006', lookup_age(35))
        self.assertTrue(ids & {movie for movie, cert in CERTS.items() if cert in ('R', None)})

    def test_failed_lookup_is_served_as_under_13(self):
        ids = self.get('3001', Mock(side_effect=UserNotFoundError()))
        self.assertLessEqual(ids, ALLOWED[UNDER_13])
        self.assertIn('age_source=not_found age_bracket=under_13', self.log)

    def test_unknown_new_user_is_served_without_any_writes(self):
        ids = self.get('3101', Mock(side_effect=UserNotFoundError()))
        self.assertLessEqual(ids, ALLOWED[UNDER_13])
        self.assertIn('age_source=not_found age_bracket=under_13', self.log)
        self.assertIsNone(users.get('3101'))
        self.assertIsNone(self.store.claim_next())
        self.serve_record.assert_not_called()

    def test_new_user_is_still_created_when_lookup_fails(self):
        for user_id, error in (('3102', TimeoutError()), ('3103', RuntimeError('api down'))):
            with self.subTest(user_id=user_id):
                ids = self.get(user_id, Mock(side_effect=error))
                self.assertLessEqual(ids, ALLOWED[UNDER_13])
                self.assertIsNotNone(users.get(user_id))
                self.assertEqual(self.store.claim_next()['user_id'], user_id)
                self.assertEqual(self.serve_record.call_args.kwargs['user_id'], user_id)

    def test_found_new_user_is_created_queued_and_saved(self):
        ids = self.get('3104', lookup_age(35))
        self.assertTrue(ids & {movie for movie, cert in CERTS.items() if cert in ('R', None)})
        self.assertEqual(users.get('3104').age, 35)
        self.assertEqual(self.store.claim_next()['user_id'], '3104')

    def test_existing_stub_not_found_keeps_row_and_serve_record(self):
        users.create(user_id='3105')
        self.get('3105', Mock(side_effect=UserNotFoundError()))
        self.assertIsNotNone(users.get('3105'))
        self.assertEqual(self.serve_record.call_args.kwargs['user_id'], '3105')

    def test_existing_stub_without_age_is_looked_up(self):
        users.create(user_id='3004')
        lookup = lookup_age(12)
        ids = self.get('3004', lookup)
        lookup.assert_called_once_with('3004')
        self.assertLessEqual(ids, ALLOWED[UNDER_13])

    def test_saved_age_does_not_call_the_api(self):
        users.create(user_id='3007', age=14)
        lookup = Mock()
        ids = self.get('3007', lookup)
        lookup.assert_not_called()
        self.assertLessEqual(ids, ALLOWED[TEEN])
        self.assertIn('age_source=db age_bracket=13_17', self.log)

    def test_svd_route_is_filtered(self):
        users.create(user_id='1001', age=10)
        self.model['seen']['1001'] = set(range(10))  # SVD needs ten trained movies
        ids = self.get('1001', Mock())
        self.assertEqual(self.route(), 'collaborative_svd')
        self.assertLessEqual(ids, ALLOWED[UNDER_13])

    def test_llm_profile_route_is_filtered(self):
        users.create(user_id='3003', age=10)
        self.store.save_profile('3003', 'action drama', '')
        ids = self.get('3003', Mock())
        self.assertEqual(self.route(), 'llm_content')
        self.assertLessEqual(ids, ALLOWED[UNDER_13])

    def test_serving_policy_is_versioned(self):
        self.get('3006', lookup_age(35))
        self.assertIn('policy=legacy+age_filter_v1', self.log)

    def test_treatment_candidates_are_filtered(self):
        source = LoadedModelCandidates(self.model, self.store, self.index)
        for bracket in (UNDER_13, TEEN):
            with self.subTest(bracket=bracket):
                pool = source(ServingRequest('1009', frozenset(), age_bracket=bracket), 100)
                self.assertLessEqual({item.movie_id for item in pool.candidates}, ALLOWED[bracket])

    def test_treatment_defaults_to_strictest_bracket(self):
        pool = LoadedModelCandidates(self.model, self.store, self.index)(
            ServingRequest('1009', frozenset()), 100)
        self.assertLessEqual({item.movie_id for item in pool.candidates}, ALLOWED[UNDER_13])


if __name__ == '__main__':
    unittest.main()
