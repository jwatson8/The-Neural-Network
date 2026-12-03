"""Cold-start work queue interactions."""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from src.database.interactions._shared import (
    RecordNotFoundError,
    dialect_insert,
    run,
    schema_values,
)
from src.database.interactions import users
from src.database.models import ColdStartJob, utc_now
from src.database.schemas import ColdStartJobCreate, UserCreate

__all__ = [
    "enqueue", "enqueue_many", "get", "list_records", "claim", "retry", "complete",
    "create_user_and_enqueue",
]

### ----------- Helper Functions -----------


def _enqueue(session: Session, data: ColdStartJobCreate) -> ColdStartJob:
    values = schema_values(data)
    now = utc_now()
    for field in ("next_attempt_at", "created_at", "updated_at"):
        values.setdefault(field, now)
    statement = dialect_insert(session, ColdStartJob).values(**values)
    session.execute(statement.on_conflict_do_nothing(index_elements=["user_id"]))
    session.flush()
    return session.get(ColdStartJob, data.user_id)


def _enqueue_many(session: Session, records: list[ColdStartJobCreate]) -> int:
    if not records:
        return 0
    now = utc_now()
    unique = {}
    for record in records:
        values = record.model_dump()
        values["next_attempt_at"] = values["next_attempt_at"] or now
        values["created_at"] = now
        values["updated_at"] = now
        unique.setdefault(record.user_id, values)
    statement = dialect_insert(session, ColdStartJob).values(list(unique.values()))
    result = session.execute(
        statement.on_conflict_do_nothing(index_elements=["user_id"]).returning(
            ColdStartJob.user_id
        )
    )
    session.flush()
    return len(result.scalars().all())


def _get(session: Session, user_id: str) -> ColdStartJob | None:
    return session.get(ColdStartJob, user_id)


def _list(
    session: Session,
    *,
    status: Literal["pending", "processing"] | None,
    offset: int,
    limit: int,
) -> list[ColdStartJob]:
    statement = select(ColdStartJob)
    if status is not None:
        statement = statement.where(ColdStartJob.status == status)
    statement = (
        statement.order_by(ColdStartJob.created_at, ColdStartJob.user_id)
        .offset(offset)
        .limit(min(limit, 1000))
    )
    return list(session.exec(statement).all())


def _claim(session: Session, *, lease_seconds: int) -> ColdStartJob | None:
    now = utc_now()
    statement = (
        select(ColdStartJob)
        .where(
            ColdStartJob.next_attempt_at <= now,
            or_(
                ColdStartJob.status == "pending",
                and_(
                    ColdStartJob.status == "processing", ColdStartJob.lease_until <= now
                ),
            ),
        )
        .order_by(ColdStartJob.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = session.exec(statement).first()
    if job is None:
        return None
    job.status = "processing"
    job.attempts += 1
    job.lease_until = now + timedelta(seconds=lease_seconds)
    job.updated_at = now
    job.last_error = None
    session.add(job)
    session.flush()
    session.refresh(job)
    return job


def _retry(
    session: Session, job: ColdStartJob, error: str, *, max_delay_seconds: int
) -> ColdStartJob:
    now = utc_now()
    delay = min(2 ** min(job.attempts, 10), max_delay_seconds)
    job.status = "pending"
    job.next_attempt_at = now + timedelta(seconds=delay)
    job.lease_until = None
    job.updated_at = now
    job.last_error = error
    session.add(job)
    session.flush()
    session.refresh(job)
    return job


def _complete(session: Session, user_id: str) -> bool:
    job = session.get(ColdStartJob, user_id)
    if job is None:
        return False
    session.delete(job)
    session.flush()
    return True


### ----------- Individual Functions -----------


def create_user_and_enqueue(user_id: str) -> bool:
    """Atomically create an absent user and enqueue its initial profile job."""
    user = UserCreate(user_id=user_id)
    job = ColdStartJobCreate(user_id=user_id)

    def operation(session):
        skipped = users._create_missing_many(session, [user])
        if skipped:
            return False
        _enqueue(session, job)
        return True

    return run(operation)


def enqueue(
    *,
    user_id: str,
    status: Literal["pending", "processing"] = "pending",
    attempts: int = 0,
    next_attempt_at: datetime | None = None,
    lease_until: datetime | None = None,
    last_error: str | None = None,
) -> ColdStartJob:
    """Idempotently enqueue a user for cold-start profile generation.

    New jobs normally need only ``user_id``. Status, attempts, schedule, lease, and
    error fields support restoration/backfill and are validated before insertion.
    """
    data = ColdStartJobCreate(**locals())
    return run(lambda session: _enqueue(session, data))


def enqueue_many(
    records: Iterable[ColdStartJobCreate | Mapping[str, object]],
) -> int:
    """Idempotently enqueue a batch of known users."""
    validated = [ColdStartJobCreate.model_validate(record) for record in records]
    if not validated:
        return 0
    return run(lambda session: _enqueue_many(session, validated))


def get(user_id: str) -> ColdStartJob | None:
    """Return a user's pending or processing cold-start job, or ``None``."""
    return run(lambda session: _get(session, user_id))


def list_records(
    *,
    status: Literal["pending", "processing"] | None = None,
    offset: int = 0,
    limit: int = 100,
) -> list[ColdStartJob]:
    """List cold-start jobs in stable creation order with optional status filtering."""
    if offset < 0:
        raise ValueError("offset must be non-negative")
    if limit < 1:
        raise ValueError("limit must be positive")
    return run(
        lambda session: _list(
            session, status=status, offset=offset, limit=limit
        )
    )


def claim(*, lease_seconds: int = 60) -> ColdStartJob | None:
    """Atomically claim the next eligible job for ``lease_seconds``, or return ``None``."""
    return run(lambda session: _claim(session, lease_seconds=lease_seconds))


def retry(*, user_id: str, error: str, max_delay_seconds: int = 900) -> ColdStartJob:
    """Release a claimed job and schedule its exponential-backoff retry."""

    def operation(session):
        job = session.get(ColdStartJob, user_id)
        if job is None:
            raise RecordNotFoundError(f"Cold-start job not found: {user_id}")
        return _retry(session, job, error, max_delay_seconds=max_delay_seconds)

    return run(operation)


def complete(user_id: str) -> bool:
    """Delete a completed job; return ``False`` when it was already absent."""
    return run(lambda session: _complete(session, user_id))
