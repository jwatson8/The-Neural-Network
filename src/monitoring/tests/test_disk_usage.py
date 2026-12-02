"""Disk usage readings: measurement, persistence, worker wiring and alert plumbing."""

import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, create_engine

from src.database.interactions import monitoring_disk_usage
from src.monitoring import disk_usage, monitoring_worker
from src.monitoring.grafana import provision_reader
from src.monitoring.schemas import MonitoringConfig

ROOT = Path(__file__).resolve().parents[3]
GIB = 1024**3


class StopAfterOneRun:
    def __init__(self):
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, _timeout):
        self.stopped = True
        return True


class DiskUsageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        SQLModel.metadata.create_all(self.engine)
        engine_patch = patch("src.database.database.get_engine", return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.addCleanup(self.engine.dispose)

    def test_measure_matches_df_including_root_reserve(self):
        # 100 GiB disk, 30 GiB free of which 5 GiB is reserved for root.
        stats = SimpleNamespace(f_frsize=4096, f_blocks=100 * GIB // 4096,
                                f_bfree=30 * GIB // 4096, f_bavail=25 * GIB // 4096)
        with patch.object(disk_usage.os, "statvfs", return_value=stats) as statvfs:
            reading = disk_usage.measure("/data")

        statvfs.assert_called_once_with("/data")
        self.assertEqual(reading, {"path": "/data", "total_bytes": 100 * GIB,
                                   "used_bytes": 70 * GIB, "available_bytes": 25 * GIB})

    def test_record_persists_df_style_ratio_and_latest_returns_newest(self):
        monitoring_disk_usage.create(path="/", total_bytes=100, used_bytes=50,
                                     available_bytes=50,
                                     measured_at=datetime(2026, 12, 1, tzinfo=UTC))
        with patch.object(disk_usage, "measure", return_value={
            "path": "/", "total_bytes": 100 * GIB, "used_bytes": 70 * GIB,
            "available_bytes": 25 * GIB,
        }), patch.dict(os.environ, {}, clear=True):
            disk_usage.record()

        newest = monitoring_disk_usage.latest("/")
        self.assertAlmostEqual(newest.used_ratio, 70 / 95)
        self.assertGreater(newest.used_ratio * 100, 73)

    def test_full_disk_reads_as_one_hundred_percent(self):
        reading = monitoring_disk_usage.create(path="/", total_bytes=100,
                                               used_bytes=95, available_bytes=0)
        self.assertEqual(reading.used_ratio, 1.0)

    def test_inconsistent_or_naive_readings_are_rejected(self):
        for values in (
            dict(total_bytes=100, used_bytes=80, available_bytes=30),
            dict(total_bytes=0, used_bytes=0, available_bytes=0),
            dict(total_bytes=100, used_bytes=50, available_bytes=50,
                 measured_at=datetime(2026, 12, 1)),
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                monitoring_disk_usage.create(path="/", **values)
        self.assertIsNone(monitoring_disk_usage.latest())

    def test_worker_records_disk_even_when_workload_fails(self):
        with patch.object(disk_usage, "measure", return_value={
            "path": "/", "total_bytes": 100, "used_bytes": 85, "available_bytes": 15,
        }), patch.object(monitoring_worker, "run_monitoring_workload",
                         side_effect=RuntimeError("workload failed")), patch.object(
            monitoring_worker.data_quality_logs, "create"
        ), self.assertLogs(monitoring_worker.LOGGER, level="INFO") as captured:
            monitoring_worker.run_monitoring_worker(MonitoringConfig(), StopAfterOneRun())

        self.assertAlmostEqual(monitoring_disk_usage.latest().used_ratio, 0.85)
        self.assertTrue(any("used_percent=85.0" in line for line in captured.output))

    def test_disk_reading_failure_does_not_stop_the_workload(self):
        with patch.object(disk_usage, "record", side_effect=OSError("statvfs failed")), \
                patch.object(monitoring_worker, "run_monitoring_workload",
                             return_value=[]) as run_workload, \
                self.assertLogs(monitoring_worker.LOGGER, level="ERROR") as captured:
            monitoring_worker.run_monitoring_worker(MonitoringConfig(), StopAfterOneRun())

        run_workload.assert_called_once()
        self.assertIn("disk_usage_record_failed", captured.output[0])

    def test_migration_grafana_reader_and_alert_cover_the_table(self):
        migration = (ROOT / "src/database/migrations/add_monitoring_schema.sql").read_text()
        self.assertIn("CREATE TABLE IF NOT EXISTS monitoring_disk_usage", migration)
        self.assertIn("monitoring_disk_usage", provision_reader.READABLE_TABLES)
        rules = (ROOT / "src/monitoring/grafana/provisioning/alerting/"
                 "operational-rules.yaml").read_text()
        self.assertIn("uid: vm-disk-usage-high", rules)
        self.assertIn("FROM monitoring_disk_usage", rules)
        self.assertIn("{params: [80], type: gt}", rules)


if __name__ == "__main__":
    unittest.main()
