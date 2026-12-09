"""User table interactions."""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import and_, case, func, or_, update as sql_update
from sqlmodel import Session, select

from src.database.interactions._shared import (
    UNSET,
    RecordNotFoundError,
    UnsetType,
    create_missing_records,
    create_record,
    run,
    schema_values,
    supplied,
    update_record,
)
from src.database.interactions._shared import (
    list_records as list_model_records,
)
from src.database.models import User
from src.database.schemas import UserCreate, UserUpdate

__all__ = [
    "create", "get", "update", "list_records", "create_missing_many",
    "get_existing_ids",
    "list_missing_age_ids", "fill_missing_ages",
    "clean_details", "list_unfetched_ids", "fill_missing_details",
]

MAX_AGE_BATCH_SIZE = 200
MAX_STORED_AGE = 2**31 - 1  # PostgreSQL INTEGER limit.
# Descriptive User API fields stored on users, besides age.
DETAIL_FIELDS = ("occupation", "gender", "self_description_likes", "self_description_dislikes")


### ----------- Helper Functions -----------
def _create(session: Session, data: UserCreate) -> User:
    return create_record(session, User, schema_values(data))


def _get(session: Session, user_id: str) -> User | None:
    return session.get(User, user_id)


def _update(session: Session, user: User, data: UserUpdate) -> User:
    return update_record(session, user, data.model_dump(exclude_unset=True))


def _list(session: Session, *, offset: int, limit: int) -> list[User]:
    return list_model_records(session, User, offset=offset, limit=limit)


def _create_missing_many(session: Session, records: list[UserCreate]) -> list[str]:
    return create_missing_records(session, User, records, "user_id")


def _get_existing_ids(session: Session, user_ids: set[str]) -> set[str]:
    if not user_ids:
        return set()
    return set(session.exec(select(User.user_id).where(User.user_id.in_(user_ids))).all())


### ----------- Individual Functions -----------
def create(
    *,
    user_id: str,
    first_seen: datetime | None = None,
    age: int | None = None,
    occupation: str | None = None,
    gender: str | None = None,
    self_description_likes: str | None = None,
    self_description_dislikes: str | None = None,
) -> User:
    """Create and commit a user. All params must be supplied by name, e.g.: 'user_id = '42')

    Args:
        user_id: Stable external user identifier.
        first_seen: First observation time; the database supplies UTC now if omitted.
        age: Non-negative age, when known.
        occupation: Source occupation label, when known.
        gender: Source gender value, when known.
        self_description_likes: Free-text movie preferences.
        self_description_dislikes: Free-text movie dislikes.

    Returns:
        The committed user record, readable after this function returns.
    """
    data = UserCreate(**supplied(**locals()))
    return run(lambda session: _create(session, data))


def get(user_id: str) -> User | None:
    """Return the user database information identified by ``user_id``, or ``None`` when absent."""
    return run(lambda session: _get(session, user_id))


def update(
    user_id: str,
    *,
    age: int | None | UnsetType = UNSET,
    occupation: str | None | UnsetType = UNSET,
    gender: str | None | UnsetType = UNSET,
    self_description_likes: str | None | UnsetType = UNSET,
    self_description_dislikes: str | None | UnsetType = UNSET,
) -> User:
    """Update supplied fields; omit a field to preserve it or pass ``None`` to clear it. Params, except user_id, must be suppleid by name.
    Args:
        user_id: Stable external user identifier. String.
        first_seen: First observation time.
        age: Non-negative age, when known.
        occupation: Source occupation label, when known.
        gender: Source gender value, when known.
        self_description_likes: Free-text movie preferences.
        self_description_dislikes: Free-text movie dislikes.
    Returns:
        The updated user record, readable after this function returns.
    """
    changes = UserUpdate(
        **supplied(
            age=age,
            occupation=occupation,
            gender=gender,
            self_description_likes=self_description_likes,
            self_description_dislikes=self_description_dislikes,
        )
    )

    def operation(session):
        user = _get(session, user_id)
        if user is None:
            raise RecordNotFoundError(f"User not found: {user_id}")
        return _update(session, user, changes)

    return run(operation)


### ----------- Batch Functions -----------


def list_records(*, offset: int = 0, limit: int = 100) -> list[User]:
    """Return users using zero-based ``offset`` and a maximum ``limit`` of 1,000."""
    return run(lambda session: _list(session, offset=offset, limit=limit))


def create_missing_many(
    records: Iterable[UserCreate | Mapping[str, object]],
) -> list[str]:
    """Insert absent users atomically and return IDs left unchanged."""
    validated = [UserCreate.model_validate(record) for record in records]
    return run(lambda session: _create_missing_many(session, validated))


def get_existing_ids(user_ids: Iterable[str]) -> set[str]:
    """Return the supplied user identifiers that currently exist."""
    normalized = {user_id for user_id in user_ids if isinstance(user_id, str)}
    if not normalized:
        return set()
    return run(lambda session: _get_existing_ids(session, normalized))


def list_missing_age_ids(
    *, cutoff: datetime, after: str | None = None, limit: int = MAX_AGE_BATCH_SIZE
) -> list[str]:
    """Read one ID-ordered page of users first seen by cutoff with no age."""
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must include a timezone")
    if type(limit) is not int or not 1 <= limit <= MAX_AGE_BATCH_SIZE:
        raise ValueError("limit must be between 1 and 200")
    statement = select(User.user_id).where(
        User.age.is_(None), User.first_seen <= cutoff.astimezone(UTC)
    )
    if after is not None:
        statement = statement.where(User.user_id > after)
    statement = statement.order_by(User.user_id).limit(limit)
    return run(lambda session: list(session.exec(statement).all()))


def clean_details(record: Mapping[str, object]) -> tuple[dict[str, str], int]:
    """Return a User API record's storable descriptive fields and how many present values were not.

    Each field is checked on its own, so one bad value never discards the others.
    Absent and null fields are skipped; non-strings, strings PostgreSQL cannot store
    (NUL characters) and values over the column limits count as invalid.
    """
    details, invalid = {}, 0
    for field in DETAIL_FIELDS:
        value = record.get(field)
        if value is None:
            continue
        if isinstance(value, str) and "\x00" not in value:
            try:
                UserUpdate(**{field: value})
            except ValidationError:
                pass
            else:
                details[field] = value
                continue
        invalid += 1
    return details, invalid


def list_unfetched_ids(
    *, cutoff: datetime, after: str | None = None, limit: int = MAX_AGE_BATCH_SIZE
) -> list[str]:
    """Read one ID-ordered page of users first seen by cutoff whose User API record was never stored.

    That is: no age, or none of the descriptive fields. A user with a partial record
    was already stored from the API (which has nothing more), so it is not selected.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must include a timezone")
    if type(limit) is not int or not 1 <= limit <= MAX_AGE_BATCH_SIZE:
        raise ValueError("limit must be between 1 and 200")
    no_details = and_(*(getattr(User, field).is_(None) for field in DETAIL_FIELDS))
    statement = select(User.user_id).where(
        or_(User.age.is_(None), no_details), User.first_seen <= cutoff.astimezone(UTC)
    )
    if after is not None:
        statement = statement.where(User.user_id > after)
    statement = statement.order_by(User.user_id).limit(limit)
    return run(lambda session: list(session.exec(statement).all()))


def fill_missing_ages(ages: Mapping[str, int]) -> int:
    """Fill at most 200 existing NULL ages and return the committed row count."""
    return fill_missing_details(ages, {})


def fill_missing_details(
    ages: Mapping[str, int], details: Mapping[str, Mapping[str, str]]
) -> int:
    """Fill NULL ages and descriptive fields for at most 200 users; return rows changed.

    One UPDATE per call. A column is written only while it is NULL, so values set
    by serving or another writer are never overwritten, and reruns are safe.
    """
    user_ids = set(ages) | set(details)
    if len(user_ids) > MAX_AGE_BATCH_SIZE:
        raise ValueError("at most 200 users can be written per batch")
    if not user_ids:
        return 0
    if any(not isinstance(user_id, str) or not 1 <= len(user_id) <= 255 for user_id in user_ids):
        raise ValueError("expected string user IDs")
    if any(type(age) is not int or not 0 <= age <= MAX_STORED_AGE for age in ages.values()):
        raise ValueError("expected string IDs and nonnegative PostgreSQL integers")
    if any(clean_details(record) != (dict(record), 0) for record in details.values()):
        raise ValueError("expected only valid descriptive fields")

    columns = {"age": dict(ages)}
    for field in DETAIL_FIELDS:
        columns[field] = {
            user_id: record[field] for user_id, record in details.items() if field in record
        }
    table = User.__table__
    values, fillable = {}, []
    for field, by_user in columns.items():
        if by_user:
            column = table.c[field]
            values[field] = func.coalesce(column, case(by_user, value=table.c.user_id))
            fillable.append(and_(column.is_(None), table.c.user_id.in_(list(by_user))))
    if not values:
        return 0
    statement = (
        sql_update(table)
        .where(or_(*fillable))
        .values(**values)
        .returning(table.c.user_id)
    )
    return run(lambda session: len(session.execute(statement).all()))
