"""Declared experiment file, deploy-time sync and API resolution."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from src.database.interactions import experiments, recommendation_serves, users
from src.database.schemas import ExperimentCreate
from src.experimentation import active
from src.experimentation.active import ExperimentSpec, SyncError, parse_spec, sync, treatment_version
from src.service.api import create_app
from src.service.store import ProfileStore
from src.tests.test_cost_aware_treatment import scoring_model

# Just ahead of the real clock: lifecycle changes may not precede a row's creation time.
NOW = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
BOOST = ExperimentSpec('women-boost', 'women_popularity_boost', Decimal('1'), Decimal('0.5'))


class SpecTests(unittest.TestCase):
    def test_valid_and_empty_declarations(self):
        spec = parse_spec({'name': 'x', 'treatment': 'cost_aware_rerank', 'treatment_allocation': '0.25'})
        self.assertEqual(spec, ExperimentSpec('x', 'cost_aware_rerank', Decimal('1'), Decimal('0.25')))
        self.assertEqual(parse_spec({'name': None}), ExperimentSpec(None))
        self.assertEqual(active.load_spec().treatment, 'women_popularity_boost')  # The shipped file.

    def test_invalid_declarations(self):
        for payload in ([], {}, {'name': None, 'treatment': 'cost_aware_rerank'}, {'name': ' ', 'treatment': 'cost_aware_rerank'},
                        {'name': 'x', 'treatment': 'other'}, {'name': 'x', 'treatment': 'cost_aware_rerank', 'extra': 1},
                        {'name': 'x', 'treatment': 'cost_aware_rerank', 'traffic_allocation': '1.5'},
                        {'name': 'x', 'treatment': 'cost_aware_rerank', 'treatment_allocation': 0.5}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_spec(payload)


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        event.listen(self.engine, 'connect', lambda connection, _: connection.execute('PRAGMA foreign_keys=ON'))
        SQLModel.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        engine_patch = patch('src.database.database.get_engine', return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)

    def experiment(self, name, status='running', **overrides):
        return experiments.create(ExperimentCreate(**(dict(
            name=name, status=status, starts_at=NOW - timedelta(days=3),
            control_policy='legacy+age_filter_v1', control_version='model-v1',
            treatment_policy='cost_aware_rerank', treatment_version=treatment_version('cost_aware_rerank', 'model-v1'),
            traffic_allocation='1', treatment_allocation='0.5') | overrides)))

    def status(self, name):
        return experiments.get_by_name(name).status


class SyncTests(DatabaseCase):
    def test_creates_declared_experiment_and_reruns_are_unchanged(self):
        summary = sync(BOOST, 'model-v1', now=NOW, report=Mock())
        self.assertEqual(summary['action'], 'created')
        row = experiments.get_by_name('women-boost')
        self.assertEqual((row.status, row.control_version, row.treatment_policy), ('running', 'model-v1', 'women_popularity_boost'))
        self.assertEqual(row.treatment_version, treatment_version('women_popularity_boost', 'model-v1'))
        self.assertEqual((row.traffic_allocation, row.treatment_allocation), (Decimal('1'), Decimal('0.5')))
        again = sync(BOOST, 'model-v1', now=NOW + timedelta(hours=1), report=Mock())
        self.assertEqual((again['action'], again['experiment_id']), ('unchanged', summary['experiment_id']))
        self.assertEqual(len(experiments.list_records()), 1)

    def test_ends_other_active_experiments_with_final_reports(self):
        cost = self.experiment('cost-aware')
        paused = self.experiment('paused-one', status='paused')
        draft = self.experiment('draft-one', status='draft', starts_at=None)
        self.experiment('old-done', status='completed')
        report = Mock()
        summary = sync(BOOST, 'model-v1', now=NOW, report=report)
        self.assertEqual(sorted(summary['ended']), ['cost-aware', 'paused-one'])
        self.assertEqual((self.status('cost-aware'), self.status('paused-one'), self.status('draft-one')),
                         ('completed', 'completed', 'draft'))
        reported = {call.kwargs['experiment_id']: call.kwargs for call in report.call_args_list}
        self.assertEqual(set(reported), {cost.experiment_id, paused.experiment_id})
        self.assertTrue(all(kw['persist'] and kw['window_end'] == NOW for kw in reported.values()))
        self.assertEqual(reported[cost.experiment_id]['window_start'], NOW - timedelta(days=3))
        self.assertEqual(self.status('women-boost'), 'running')
        self.assertIsNotNone(draft)

    def test_report_failure_is_logged_and_does_not_stop_the_switch(self):
        self.experiment('cost-aware')
        with self.assertLogs('src.experimentation.active', 'WARNING') as logs:
            summary = sync(BOOST, 'model-v1', now=NOW, report=Mock(side_effect=RuntimeError('boom')))
        self.assertEqual(summary['reports_failed'], ['cost-aware'])
        self.assertEqual((self.status('cost-aware'), summary['action']), ('completed', 'created'))
        self.assertIn('report_cli', logs.output[0])

    def test_changed_declaration_under_same_name_fails_before_ending_anything(self):
        self.experiment('cost-aware')
        sync(BOOST, 'model-v1', now=NOW, report=Mock())
        self.experiment('another')
        for spec, model in ((BOOST, 'model-v2'),
                            (ExperimentSpec('women-boost', 'women_popularity_boost', Decimal('1'), Decimal('0.3')), 'model-v1')):
            with self.subTest(model=model), self.assertRaisesRegex(SyncError, 'new name'):
                sync(spec, model, now=NOW, report=Mock())
        self.assertEqual(self.status('another'), 'running')

    def test_ended_declared_experiment_stays_ended_and_paused_one_resumes(self):
        sync(BOOST, 'model-v1', now=NOW, report=Mock())
        row = experiments.get_by_name('women-boost')
        from src.database.schemas import ExperimentLifecycleUpdate
        experiments.transition(ExperimentLifecycleUpdate(experiment_id=row.experiment_id, status='paused', occurred_at=NOW))
        self.assertEqual(sync(BOOST, 'model-v1', now=NOW, report=Mock())['action'], 'started')
        self.assertEqual(self.status('women-boost'), 'running')
        experiments.transition(ExperimentLifecycleUpdate(experiment_id=row.experiment_id, status='completed', occurred_at=NOW))
        self.experiment('other')
        with self.assertLogs('src.experimentation.active', 'WARNING'):
            summary = sync(BOOST, 'model-v1', now=NOW, report=Mock())
        # An ended declared experiment stays ended; the deploy still succeeds.
        self.assertEqual((summary['action'], summary['ended']), ('already_ended', ['other']))
        self.assertEqual(self.status('women-boost'), 'completed')

    def test_no_declared_experiment_ends_all_and_creates_nothing(self):
        self.experiment('cost-aware')
        summary = sync(ExperimentSpec(None), None, now=NOW, report=Mock())
        self.assertEqual((summary['ended'], summary['action']), (['cost-aware'], 'none'))
        self.assertEqual(len(experiments.list_records()), 1)
        with self.assertRaisesRegex(SyncError, 'model version'):
            sync(BOOST, None, now=NOW, report=Mock())


class EndTests(DatabaseCase):
    def test_end_completes_the_experiment_with_a_final_report(self):
        sync(BOOST, 'model-v1', now=NOW, report=Mock())
        self.experiment('unrelated')
        report = Mock()
        summary = active.end('women-boost', now=NOW + timedelta(days=1), report=report)
        self.assertEqual((summary['action'], summary['ended']), ('ended', ['women-boost']))
        self.assertEqual((self.status('women-boost'), self.status('unrelated')), ('completed', 'running'))
        kwargs = report.call_args.kwargs
        self.assertEqual((kwargs['window_start'], kwargs['window_end'], kwargs['persist']),
                         (NOW, NOW + timedelta(days=1), True))
        again = active.end('women-boost', now=NOW + timedelta(days=2), report=report)
        self.assertEqual(again['action'], 'already_ended')
        self.assertEqual(report.call_count, 1)

    def test_end_rejects_unknown_and_draft_experiments(self):
        self.experiment('draft-one', status='draft', starts_at=None)
        for name in ('missing', 'draft-one'):
            with self.subTest(name=name), self.assertRaises(SyncError):
                active.end(name, now=NOW, report=Mock())

    def test_end_command_uses_the_declared_name_and_ignores_the_enable_flag(self):
        sync(active.load_spec(), 'model-v1', now=NOW, report=Mock())
        out, err = io.StringIO(), io.StringIO()
        with patch.dict('os.environ', {}, clear=True), redirect_stdout(out), redirect_stderr(err), \
                patch('src.experimentation.reporting.generate_report', side_effect=AssertionError('no report')):
            self.assertEqual(active.main(['end']), 0, err.getvalue())
        self.assertIn('"action": "ended"', out.getvalue())
        self.assertEqual(self.status('women-popularity-boost'), 'completed')


class CommandTests(DatabaseCase):
    def run_main(self, env, *extra):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict('os.environ', env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = active.main(['sync', *extra])
        return code, out.getvalue(), err.getvalue()

    def test_report_flag_generates_final_reports(self):
        self.experiment('cost-aware')
        with patch('src.experimentation.reporting.generate_report') as report:
            code, out, _ = self.run_main({'EXPERIMENTS_ENABLED': 'true', 'CONTROL_MODEL_VERSION': 'model-v1',
                                          'TREATMENT_MODEL_VERSION': 'model-v1'}, '--report')
        self.assertEqual(code, 0, out)
        self.assertEqual(report.call_count, 1)

    def test_disabled_experiments_skip_without_database_access(self):
        with patch('src.experimentation.active.sync', side_effect=AssertionError('no sync')):
            code, out, _ = self.run_main({})
        self.assertEqual(code, 0)
        self.assertIn('skipped', out)

    def test_model_pins_must_be_set_and_equal(self):
        self.experiment('cost-aware')
        for env in ({'CONTROL_MODEL_VERSION': 'a', 'TREATMENT_MODEL_VERSION': 'b'}, {'CONTROL_MODEL_VERSION': 'a'}):
            with self.subTest(env=env):
                code, out, err = self.run_main({'EXPERIMENTS_ENABLED': 'true', **env})
                self.assertEqual(code, 1)
                self.assertIn('must both be set and equal', err)
        self.assertEqual(self.status('cost-aware'), 'running')

    def test_sync_switches_experiments_without_a_report_by_default(self):
        self.experiment('cost-aware')
        with patch('src.experimentation.reporting.generate_report', side_effect=AssertionError('no report')):
            code, out, _ = self.run_main({'EXPERIMENTS_ENABLED': 'true', 'CONTROL_MODEL_VERSION': 'model-v1',
                                          'TREATMENT_MODEL_VERSION': 'model-v1'})
        self.assertIn('"reports_failed": []', out)
        self.assertEqual(code, 0, out)
        self.assertIn('"action": "created"', out)
        self.assertEqual(self.status('cost-aware'), 'completed')
        self.assertEqual(self.status('women-popularity-boost'), 'running')


class DeclaredServingTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.spec_path = Path(directory.name) / 'experiment.json'
        # All-treatment so the arm is deterministic despite random experiment IDs.
        self.spec_path.write_text(json.dumps({'name': 'women-boost', 'treatment': 'women_popularity_boost',
                                              'treatment_allocation': '1'}))
        self.model = scoring_model()
        self.store = ProfileStore()

    def serve(self, user):
        users.create_missing_many([{'user_id': user}])
        app = create_app(user_lookup=lambda user_id: {'age': 30, 'gender': 'F'}, model=self.model,
                         profile_store=self.store,
                         config=dict(TESTING=True, EXPERIMENTS_ENABLED=True, EXPERIMENT_SPEC_PATH=str(self.spec_path)))
        self.assertEqual(app.test_client().get('/recommend/' + user).status_code, 200)
        record, = recommendation_serves.search(user_id=user).records
        return record

    def test_api_serves_the_declared_experiment_after_sync(self):
        sync(active.load_spec(self.spec_path), 'trained-model-v1', now=datetime.now(UTC) - timedelta(minutes=1), report=Mock())
        record = self.serve('3001')
        self.assertEqual(record.model_route, 'women_boost:popularity_fallback')
        self.assertIsNotNone(record.experiment_assignment_id)

    def test_missing_declared_experiment_serves_control(self):
        with self.assertLogs('src.experimentation.active', 'ERROR'):
            record = self.serve('3002')
        self.assertEqual(record.model_route, 'popularity_fallback')
        self.assertIsNone(record.experiment_assignment_id)


if __name__ == '__main__':
    unittest.main()
