"""Schedule complete monitoring workloads in a single worker process."""

import logging
import os
import signal
import time
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

from src.database.interactions import data_quality_logs
from src.monitoring import disk_usage
from src.monitoring.healthchecks import HealthchecksClient
from src.monitoring.schemas import MonitoringConfig
from src.monitoring.workload import run_monitoring_workload

LOGGER = logging.getLogger(__name__)


def _persist_monitoring_failure(error: Exception, duration: float) -> None:
    try:
        data_quality_logs.create(
            source="monitoring",
            severity="ERROR",
            issue_type="monitoring_run_failure",
            error_details=[{"error_type": type(error).__name__}],
            log_metadata={
                "operation": "monitoring_workload",
                "duration_seconds": round(duration, 3),
            },
        )
    except Exception:
        LOGGER.error("monitoring_failure_persistence_failed")


def _record_disk_usage() -> None:
    """Record disk usage independently, so the alert works even if the workload fails."""
    try:
        reading = disk_usage.record()
        LOGGER.info(
            "disk_usage_recorded path=%s used_percent=%.1f",
            reading.path,
            reading.used_ratio * 100,
        )
    except Exception:
        LOGGER.exception("disk_usage_record_failed")


def run_monitoring_worker(
    config: MonitoringConfig,
    stop_event: Event,
    healthchecks: HealthchecksClient | None = None,
) -> None:
    """Run immediately, then reconcile on UTC bucket boundaries."""
    LOGGER.info(
        "monitoring_worker_started bucket_minutes=%d", config.bucket_minutes
    )
    while not stop_event.is_set():
        _record_disk_usage()
        run_id = uuid4()
        if healthchecks is not None:
            healthchecks.ping(run_id, "start")
        started_at = time.monotonic()
        try:
            saved_runs = run_monitoring_workload(config)
            duration = time.monotonic() - started_at
            if healthchecks is not None:
                healthchecks.ping(run_id)
            LOGGER.info(
                "monitoring_run_completed bucket_count=%d duration_seconds=%.3f",
                len(saved_runs),
                duration,
            )
        except Exception as error:
            duration = time.monotonic() - started_at
            if healthchecks is not None:
                healthchecks.ping(run_id, "fail")
            LOGGER.exception(
                "monitoring_run_failed duration_seconds=%.3f",
                duration,
            )
            _persist_monitoring_failure(error, duration)

        now = datetime.now(UTC)
        bucket_seconds = config.bucket_minutes * 60
        elapsed_seconds = now.minute * 60 + now.second + now.microsecond / 1_000_000
        delay = bucket_seconds - elapsed_seconds % bucket_seconds
        stop_event.wait(delay)
    LOGGER.info("monitoring_worker_stopped")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    stop_event = Event()

    def request_shutdown(signum, _frame):
        LOGGER.info("monitoring_worker_shutdown_requested signal=%d", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    healthchecks_url = os.getenv("HEALTHCHECKS_MONITORING_URL", "").strip()
    if not healthchecks_url:
        raise RuntimeError("Set HEALTHCHECKS_MONITORING_URL before enabling monitoring")
    run_monitoring_worker(
        MonitoringConfig(),
        stop_event,
        HealthchecksClient(healthchecks_url),
    )


if __name__ == "__main__":
    main()
