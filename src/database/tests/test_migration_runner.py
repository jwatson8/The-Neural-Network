"""Tests for ordered application of independently owned migrations."""

import unittest
from unittest.mock import Mock, patch

from src.database.migrations.apply_all import migrate_all


class MigrationRunnerTests(unittest.TestCase):
    def test_applies_migrations_in_deployment_order(self):
        engine = Mock()
        calls = []
        with patch(
            "src.database.migrations.apply_all.add_experimentation_schema.migrate",
            side_effect=lambda *_args, **_kwargs: calls.append("experiments"),
        ) as experiments, patch(
            "src.database.migrations.apply_all.add_monitoring_schema.migrate",
            side_effect=lambda *_args, **_kwargs: calls.append("monitoring"),
        ) as monitoring, patch(
            "src.database.migrations.apply_all.add_rejected_requests_schema.migrate",
            side_effect=lambda *_args, **_kwargs: calls.append("rejected_requests"),
        ) as rejected, patch(
            "src.database.migrations.apply_all.add_stream_event_retention_schema.migrate",
            side_effect=lambda *_args, **_kwargs: calls.append("stream_event_retention"),
        ) as retention, patch(
            "src.database.migrations.apply_all.add_movie_certifications.migrate",
            side_effect=lambda *_args, **_kwargs: calls.append("movie_certifications"),
        ) as certifications, patch(
            "src.database.migrations.apply_all.add_feedback_metadata.migrate",
            side_effect=lambda *_args, **_kwargs: calls.append("feedback_metadata"),
        ) as feedback:
            migrate_all(engine, bootstrap_if_empty=True)

        self.assertEqual(
            calls,
            ["experiments", "monitoring", "rejected_requests", "stream_event_retention", "movie_certifications", "feedback_metadata"],
        )
        experiments.assert_called_once_with(engine, bootstrap_if_empty=True)
        monitoring.assert_called_once_with(engine)
        rejected.assert_called_once_with(engine)
        retention.assert_called_once_with(engine)
        certifications.assert_called_once_with(engine)
        feedback.assert_called_once_with(engine)

    def test_stops_before_monitoring_when_experiment_migration_fails(self):
        with patch(
            "src.database.migrations.apply_all.add_experimentation_schema.migrate",
            side_effect=RuntimeError("failed"),
        ), patch(
            "src.database.migrations.apply_all.add_monitoring_schema.migrate"
        ) as monitoring, patch(
            "src.database.migrations.apply_all.add_rejected_requests_schema.migrate"
        ) as rejected, patch(
            "src.database.migrations.apply_all.add_stream_event_retention_schema.migrate"
        ) as retention, patch(
            "src.database.migrations.apply_all.add_movie_certifications.migrate"
        ) as certifications, patch(
            "src.database.migrations.apply_all.add_feedback_metadata.migrate"
        ) as feedback:
            with self.assertRaisesRegex(RuntimeError, "failed"):
                migrate_all(Mock())

        monitoring.assert_not_called()
        rejected.assert_not_called()
        retention.assert_not_called()
        certifications.assert_not_called()
        feedback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
