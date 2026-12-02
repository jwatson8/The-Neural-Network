"""Append-only filesystem usage readings recorded by the monitoring worker."""

from datetime import datetime

from sqlmodel import select

from src.database.interactions._shared import create_record, run, schema_values
from src.database.models import MonitoringDiskUsage
from src.database.schemas import MonitoringDiskUsageCreate

__all__ = ["create", "latest"]


def create(
    *, path: str, total_bytes: int, used_bytes: int, available_bytes: int,
    measured_at: datetime | None = None,
) -> MonitoringDiskUsage:
    """Commit one reading; `used_ratio` is derived like `df` Use%.

    `available_bytes` is the space usable by non-root processes (statvfs
    f_bavail), so the ratio reaches 1 when PostgreSQL can no longer write.
    """
    data = MonitoringDiskUsageCreate(**locals())
    values = schema_values(data)
    in_use = data.used_bytes + data.available_bytes
    values["used_ratio"] = data.used_bytes / in_use if in_use else 1.0
    return run(lambda session: create_record(session, MonitoringDiskUsage, values))


def latest(path: str | None = None) -> MonitoringDiskUsage | None:
    """Return the newest reading, optionally for one path, or None."""
    statement = select(MonitoringDiskUsage)
    if path is not None:
        statement = statement.where(MonitoringDiskUsage.path == path)
    statement = statement.order_by(MonitoringDiskUsage.measured_at.desc()).limit(1)
    return run(lambda session: session.exec(statement).first())
