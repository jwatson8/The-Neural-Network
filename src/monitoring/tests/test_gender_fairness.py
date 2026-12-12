"""Tests for gender-fairness (popularity precision@20 by gender) monitoring buckets."""

import json
import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from src.database.interactions import gender_fairness_counts, monitoring_runs
from src.database.migrations import add_monitoring_schema
from src.database.models import (
    Movie,
    MonitoringRun,
    RecommendationServe,
    User,
    UserMovieHistory,
)
from src.monitoring.calculations import calculate_gender_fairness_buckets
from src.monitoring.grafana import provision_reader
from src.monitoring.schemas import (
    EvaluationWindow,
    GenderFairnessSummary,
    MonitoringConfig,
    MonitorResult,
)

START = datetime(2026, 1, 2, tzinfo=UTC)
LAG = timedelta(hours=24)
FAIRNESS_COLUMNS = [
    "fairness_women_serve_count",
    "fairness_women_hit_count",
    "fairness_men_serve_count",
    "fairness_men_hit_count",
]
GRAFANA = Path(__file__).parents[1] / "grafana"


def window(offset_minutes: int) -> EvaluationWindow:
    start = START + timedelta(minutes=offset_minutes)
    return EvaluationWindow(start=start, end=start + timedelta(minutes=5))


class GenderFairnessSummaryTests(unittest.TestCase):
    def test_defaults_to_zero_and_caps_hits_at_twenty_per_serve(self):
        self.assertEqual(GenderFairnessSummary().women_serve_count, 0)
        GenderFairnessSummary(women_serve_count=1, women_hit_count=20)
        for values in ({"women_serve_count": 1, "women_hit_count": 21},
                       {"men_serve_count": 0, "men_hit_count": 1}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                GenderFairnessSummary(**values)


class GenderFairnessCalculationTests(unittest.TestCase):
    def test_rows_map_to_windows_and_empty_windows_stay_zero(self):
        aggregate = Mock(return_value=[
            {"bucket_start": START.replace(tzinfo=None), "women_serve_count": 4,
             "women_hit_count": 3, "men_serve_count": 10, "men_hit_count": 9},
            {"bucket_start": START + timedelta(hours=1), "women_serve_count": 1,
             "women_hit_count": 1, "men_serve_count": 1, "men_hit_count": 1},
        ])
        config = MonitoringConfig(fairness_rating_hours=12, fairness_good_rating=8)

        summaries = calculate_gender_fairness_buckets(
            [window(0), window(5)], config, aggregate=aggregate
        )

        aggregate.assert_called_once_with(
            start=START, end=START + timedelta(minutes=10), bucket_minutes=5,
            lag_hours=12, good_rating=8,
        )
        self.assertEqual(summaries[START].women_serve_count, 4)
        self.assertEqual(summaries[START].men_hit_count, 9)
        self.assertEqual(summaries[START + timedelta(minutes=5)], GenderFairnessSummary())

    def test_no_windows_skip_the_query(self):
        aggregate = Mock()
        self.assertEqual(
            calculate_gender_fairness_buckets([], MonitoringConfig(), aggregate=aggregate), {}
        )
        aggregate.assert_not_called()


class GenderFairnessQueryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        SQLModel.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        engine_patch = patch("src.database.database.get_engine", return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)

    def serve(self, session, user_id, served_at, movie_ids, route="popularity_fallback"):
        session.add(RecommendationServe(
            user_id=user_id, served_at=served_at, model_route=route, model_version="v1",
            recommendations=[{"movie_id": movie_id} for movie_id in movie_ids],
            request_received_at=served_at, serve_duration_ms=1,
        ))

    def rate(self, session, user_id, movie_id, rating, rated_at):
        session.add(UserMovieHistory(user_id=user_id, movie_id=movie_id,
                                     latest_rating=rating, last_recorded_rating_at=rated_at))

    def test_scores_serves_from_one_lag_earlier_by_gender(self):
        served = START - LAG + timedelta(minutes=1)
        with Session(self.engine) as session:
            session.add_all([
                User(user_id="woman", gender="F"), User(user_id="man", gender="M"),
                User(user_id="unknown"), User(user_id="treated", gender="F"),
                *[Movie(movie_id=f"m{i}", title=f"m{i}") for i in range(5)],
            ])
            self.serve(session, "woman", served, ["m0", "m1", "m2", "m3"])
            self.serve(session, "man", served, ["m0", "m1"])
            # Next bucket, still scored; outside the range, ignored.
            self.serve(session, "man", served + timedelta(minutes=5), ["m4"])
            self.serve(session, "man", served + timedelta(minutes=10), ["m0"])
            # Excluded: no gender, and an experiment treatment route.
            self.serve(session, "unknown", served, ["m0"])
            self.serve(session, "treated", served, ["m0"],
                       route="women_boost:popularity_fallback")
            self.rate(session, "woman", "m0", 9, served + timedelta(hours=2))   # hit
            self.rate(session, "woman", "m1", 6, served + timedelta(hours=2))   # not good
            self.rate(session, "woman", "m2", 8, served + timedelta(hours=25))  # too late
            self.rate(session, "woman", "m3", 10, served - timedelta(hours=1))  # before serve
            self.rate(session, "man", "m0", 7, served + timedelta(hours=1))     # hit
            self.rate(session, "man", "m1", 10, served + LAG)                   # hit, at the edge
            self.rate(session, "man", "m4", 8, served + timedelta(hours=3))     # hit
            self.rate(session, "unknown", "m0", 10, served + timedelta(hours=1))
            self.rate(session, "treated", "m0", 10, served + timedelta(hours=1))
            session.commit()

        rows = gender_fairness_counts.aggregate(
            start=START, end=START + timedelta(minutes=10), bucket_minutes=5,
            lag_hours=24, good_rating=7,
        )

        self.assertEqual(rows, [
            {"bucket_start": START, "women_serve_count": 1, "women_hit_count": 1,
             "men_serve_count": 1, "men_hit_count": 2},
            {"bucket_start": START + timedelta(minutes=5), "women_serve_count": 0,
             "women_hit_count": 0, "men_serve_count": 1, "men_hit_count": 1},
        ])

    def test_postgres_query_scores_only_the_production_popularity_route(self):
        sql = gender_fairness_counts._POSTGRES_SQL
        self.assertEqual(gender_fairness_counts.ROUTE, "popularity_fallback")
        self.assertIn("s.model_route = :route", sql)
        self.assertIn("u.gender IN ('F', 'M')", sql)
        self.assertIn("history.latest_rating >= :good_rating", sql)
        self.assertIn("serves.served_at + make_interval(hours => :lag_hours)", sql)


class GenderFairnessPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        SQLModel.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        engine_patch = patch("src.database.database.get_engine", return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)

    def result(self, fairness: GenderFairnessSummary) -> MonitorResult:
        return MonitorResult(
            generated_at=START + timedelta(minutes=5), window=window(0),
            licensing={"charge_count": 0, "priced_charge_count": 0, "total_license_cost": 0},
            llm={"request_count": 0, "priced_request_count": 0, "input_tokens": 0,
                 "output_tokens": 0, "estimated_cost_usd": 0},
            quality={"evaluated_rating_count": 0, "attributed_rating_count": 0,
                     "positive_rating_count": 0},
            gender_fairness=fairness,
        )

    def test_counts_are_stored_and_refreshed_by_upsert(self):
        first = monitoring_runs.upsert_many([self.result(GenderFairnessSummary(
            women_serve_count=5, women_hit_count=4, men_serve_count=9, men_hit_count=8,
        ))])[0]
        self.assertEqual(
            [getattr(first, column) for column in FAIRNESS_COLUMNS], [5, 4, 9, 8]
        )
        second = monitoring_runs.upsert_many([self.result(GenderFairnessSummary(
            women_serve_count=6, women_hit_count=5,
        ))])[0]
        self.assertEqual(second.run_id, first.run_id)
        self.assertEqual(
            [getattr(second, column) for column in FAIRNESS_COLUMNS], [6, 5, 0, 0]
        )

    def test_model_columns_and_constraint_match_monitoring_migration(self):
        self.assertLessEqual(set(FAIRNESS_COLUMNS), set(MonitoringRun.__table__.columns.keys()))
        sql = add_monitoring_schema.SQL_PATH.read_text()
        for column in FAIRNESS_COLUMNS:
            self.assertRegex(sql, rf"ADD COLUMN IF NOT EXISTS {column} INTEGER NOT NULL DEFAULT 0")
        self.assertIn("ck_monitoring_gender_fairness_counts", sql)


class GenderFairnessGrafanaTests(unittest.TestCase):
    def test_only_the_critical_alert_uses_the_rolling_day(self):
        rules = (GRAFANA / "provisioning" / "alerting" / "quality-cost-rules.yaml").read_text()
        self.assertEqual(rules.count("uid: gender-fairness-gap"), 1)
        rule = rules[rules.index("uid: gender-fairness-gap-critical"):]
        rule = rule[: rule.find("isPaused")]
        self.assertIn("{params: [0.15], type: gt}", rule)
        self.assertIn(
            "labels: {service: recommendation-model, severity: critical}", rule
        )
        self.assertIn("for: 1h", rule)
        self.assertIn("INTERVAL '24 hours'", rule)
        self.assertIn("women_serves >= 1000 AND men_serves >= 1000", rule)
        self.assertIn("dashboardUid: gender-fairness", rule)

    def test_dashboard_reads_monitoring_runs_with_alerted_thresholds(self):
        dashboard = json.loads((GRAFANA / "dashboards" / "gender-fairness.json").read_text())
        self.assertEqual(dashboard["uid"], "gender-fairness")
        gap = next(panel for panel in dashboard["panels"] if panel["id"] == 1)
        steps = [step["value"] for step in gap["fieldConfig"]["defaults"]["thresholds"]["steps"]]
        self.assertEqual(steps, [None, 0.05, 0.15])
        sql = gap["targets"][0]["rawSql"]
        self.assertIn("23 hours 55 minutes", sql)
        self.assertTrue(set(re.findall(r"FROM (monitoring_\w+)", sql)) <= set(
            provision_reader.READABLE_TABLES
        ))


if __name__ == "__main__":
    unittest.main()
