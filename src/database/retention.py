"""Rolling retention for ``stream_events``.

The course stream writes one row per watched minute (~60M rows/day), so the
table is kept as a rolling window instead of a permanent copy. Rows whose
``stored_at`` is older than ``STREAM_EVENTS_RETENTION_DAYS`` are deleted in
small batches; autovacuum then reuses the space, so the table stops growing.

Derived tables are unaffected: ``user_movie_history`` and ``licensing_costs``
keep their rows, and ``licensing_costs.source_event_id`` is a logical link.
"""

import argparse
import logging
import os
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, delete, select

from src.database.models import StreamEvent

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 4
# The daily model update reads yesterday (New York time) plus a 1-hour tail,
# i.e. up to ~2 days back. Refuse windows that would starve it.
MINIMUM_RETENTION_DAYS = 3
DEFAULT_BATCH_SIZE = 20000
DEFAULT_INTERVAL_SECONDS = 3600


def retention_days(value: str | int | None = None) -> int:
    """Return the configured window in days; reject values below the minimum."""
    raw = os.getenv("STREAM_EVENTS_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS)) if value is None else value
    try:
        days = int(str(raw).strip())
    except ValueError as error:
        raise ValueError(f"STREAM_EVENTS_RETENTION_DAYS must be an integer, got {raw!r}") from error
    if days < MINIMUM_RETENTION_DAYS:
        raise ValueError(
            f"STREAM_EVENTS_RETENTION_DAYS must be at least {MINIMUM_RETENTION_DAYS}, got {days}"
        )
    return days


def retention_cutoff(now: datetime | None = None, days: str | int | None = None) -> datetime:
    """Rows stored before this instant are outside the retention window."""
    current = now if now is not None else datetime.now(UTC)
    return current - timedelta(days=retention_days(days))


def purge_stream_events(
    engine: Engine, *, cutoff: datetime, batch_size: int = DEFAULT_BATCH_SIZE
) -> int:
    """Delete events stored before ``cutoff``, one short transaction per batch."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    deleted = 0
    while True:
        batch = (
            select(StreamEvent.event_id)
            .where(StreamEvent.stored_at < cutoff)
            .limit(batch_size)
        )
        with engine.begin() as connection:
            count = connection.execute(
                delete(StreamEvent).where(StreamEvent.event_id.in_(batch))
            ).rowcount
        deleted += count
        if count < batch_size:
            return deleted


def run_once(engine: Engine, *, days: int, batch_size: int) -> int:
    cutoff = retention_cutoff(days=days)
    started = time.monotonic()
    deleted = purge_stream_events(engine, cutoff=cutoff, batch_size=batch_size)
    logger.info(
        "stream_event_retention cutoff=%s retention_days=%d deleted=%d seconds=%.1f",
        cutoff.isoformat(), days, deleted, time.monotonic() - started,
    )
    return deleted


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Purge once and exit.")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=float(os.getenv("STREAM_EVENTS_RETENTION_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS)),
    )
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    days = retention_days()  # Fail fast on a bad setting, before touching rows.
    if args.interval_seconds <= 0:
        raise ValueError("interval must be positive")
    from src.database.database import get_engine

    engine = get_engine()
    if args.once:
        run_once(engine, days=days, batch_size=args.batch_size)
        return
    while True:
        try:
            run_once(engine, days=days, batch_size=args.batch_size)
        except Exception:
            # Keep the worker alive; the next interval retries the purge.
            logger.exception("stream_event_retention_failed")
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    main()
