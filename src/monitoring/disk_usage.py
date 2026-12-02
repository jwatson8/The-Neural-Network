"""Measure the filesystem PostgreSQL and the containers share.

Inside a container, `/` is an overlay on the host's Docker data directory, so
statvfs reports the VM disk that holds the database volume.
"""

import os

from src.database.interactions import monitoring_disk_usage

DEFAULT_PATH = "/"


def measure(path: str = DEFAULT_PATH) -> dict[str, int | str]:
    """Return total, used and non-root-available bytes, as `df` computes them."""
    stats = os.statvfs(path)
    total = stats.f_blocks * stats.f_frsize
    free = stats.f_bfree * stats.f_frsize
    return {
        "path": path,
        "total_bytes": total,
        "used_bytes": total - free,
        "available_bytes": stats.f_bavail * stats.f_frsize,
    }


def record(path: str | None = None):
    """Measure `path` (default MONITORING_DISK_PATH or `/`) and persist it."""
    path = path or os.getenv("MONITORING_DISK_PATH", "").strip() or DEFAULT_PATH
    return monitoring_disk_usage.create(**measure(path))
