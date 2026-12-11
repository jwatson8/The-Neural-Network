"""Transaction-owned experiment assignment persistence and eligibility decisions."""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlmodel import Session, select

from src.database.interactions._shared import create_record, dialect_insert, run, schema_values
from src.database.models import Experiment, ExperimentAssignment, User
from src.database.schemas import ExperimentAssignmentCreate, ExperimentDecisionRequest
from src.experimentation.assignment import assigned_variant, assignment_bucket, below_allocation
from src.experimentation.decisions import ExperimentDecision, DecisionReason

__all__ = ["create", "get", "get_for_user", "get_or_create", "decide", "decide_ordered", "list_records"]


def _create(session: Session, data: ExperimentAssignmentCreate) -> ExperimentAssignment:
    return create_record(session, ExperimentAssignment, schema_values(data))


def create(data: ExperimentAssignmentCreate) -> ExperimentAssignment:
    """Validate and commit a record; duplicates raise an integrity error."""
    validated = ExperimentAssignmentCreate.model_validate(data)
    def operation(session: Session) -> ExperimentAssignment:
        _guard_insert(session, validated)
        return _create(session, validated)

    return run(operation)


def get(assignment_id: UUID) -> ExperimentAssignment | None:
    """Return the record with this UUID, or None."""
    return run(lambda session: session.get(ExperimentAssignment, assignment_id))


def list_records(*, experiment_id: UUID | None = None, offset: int = 0, limit: int = 100) -> list[ExperimentAssignment]:
    """Read a bounded, deterministic page, optionally restricted to an experiment."""
    if offset < 0 or not 1 <= limit <= 1000:
        raise ValueError("offset must be non-negative and limit must be between 1 and 1000")
    statement = select(ExperimentAssignment)
    if experiment_id is not None:
        statement = statement.where(ExperimentAssignment.experiment_id == experiment_id)
    statement = statement.order_by(ExperimentAssignment.assigned_at.desc(), ExperimentAssignment.assignment_id.desc()).offset(offset).limit(limit)
    return run(lambda session: list(session.exec(statement).all()))


def _get_for_user(session: Session, experiment_id: UUID, user_id: str) -> ExperimentAssignment | None:
    return session.exec(select(ExperimentAssignment).where(
        ExperimentAssignment.experiment_id == experiment_id,
        ExperimentAssignment.user_id == user_id,
    )).one_or_none()


def get_for_user(*, experiment_id: UUID, user_id: str) -> ExperimentAssignment | None:
    """Read the persistent assignment for an experiment/user pair, or None."""
    return run(lambda session: _get_for_user(session, experiment_id, user_id))


def _get_or_create(session: Session, data: ExperimentAssignmentCreate) -> tuple[ExperimentAssignment, bool]:
    values = ExperimentAssignment.model_validate(schema_values(data)).model_dump()
    statement = dialect_insert(session, ExperimentAssignment).values(**values)
    inserted = session.execute(statement.on_conflict_do_nothing(
        index_elements=["experiment_id", "user_id"]
    ).returning(ExperimentAssignment.assignment_id)).scalar_one_or_none()
    # Under PostgreSQL READ COMMITTED, this separate SELECT sees a competing
    # insert once ON CONFLICT has waited for its transaction to finish.
    record = _get_for_user(session, data.experiment_id, data.user_id)
    if record is None:
        raise RuntimeError("assignment disappeared; retry the complete transaction")
    return record, inserted is not None


def get_or_create(data: ExperimentAssignmentCreate) -> tuple[ExperimentAssignment, bool]:
    """Insert once or return the winning assignment unchanged, plus whether inserted.

    This is persistence only: callers must perform eligibility/lifecycle checks.
    The Experiment Manager performs those checks in the same transaction.
    Concurrent use requires PostgreSQL's default READ COMMITTED isolation.
    """
    validated = ExperimentAssignmentCreate.model_validate(data)
    def operation(session: Session) -> tuple[ExperimentAssignment, bool]:
        _guard_insert(session, validated)
        return _get_or_create(session, validated)

    return run(operation)


def _utc_stored(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


def _lock_user(session: Session, user_id: str) -> bool:
    return session.exec(select(User.user_id).where(
        User.user_id == user_id
    ).with_for_update()).one_or_none() is not None


def _reservations(session: Session, user_id: str) -> list[tuple[Experiment, ExperimentAssignment]]:
    return list(session.exec(
        select(Experiment, ExperimentAssignment)
        .join(ExperimentAssignment, Experiment.experiment_id == ExperimentAssignment.experiment_id)
        .where(ExperimentAssignment.user_id == user_id, Experiment.status.in_(("running", "paused")))
        .order_by(Experiment.experiment_id)
        .with_for_update(read=True, of=Experiment)
    ).all())


def _guard_insert(session: Session, data: ExperimentAssignmentCreate) -> None:
    # This also serializes the lower-level writers with live decisions. Historic
    # imports can still write terminal assignments without reserving the user.
    _lock_user(session, data.user_id)
    assigned = select(ExperimentAssignment.experiment_id).where(
        ExperimentAssignment.user_id == data.user_id)
    rows = session.exec(select(Experiment).where(
        (Experiment.experiment_id == data.experiment_id) |
        (Experiment.experiment_id.in_(assigned) & Experiment.status.in_(("running", "paused")))
    ).order_by(Experiment.experiment_id).with_for_update(read=True)).all()
    reservations = {row.experiment_id for row in rows if row.status in ("running", "paused")}
    if data.experiment_id in reservations and len(reservations) > 1:
        raise ValueError("User already participates in a running or paused experiment")


def _unavailable(experiment: Experiment, instant: datetime) -> DecisionReason | None:
    if experiment.status != "running":
        return DecisionReason.INACTIVE
    if experiment.starts_at is None:
        return DecisionReason.UNSCHEDULED
    if instant < _utc_stored(experiment.starts_at):
        return DecisionReason.NOT_STARTED
    if experiment.ends_at is not None and instant >= _utc_stored(experiment.ends_at):
        return DecisionReason.EXPIRED
    return None


def _eligible(eligibility: Callable[[str], bool], experiment: Experiment) -> bool:
    allowed = eligibility(experiment.treatment_policy)
    if not isinstance(allowed, bool):
        raise ValueError("experiment eligibility must return a boolean")
    return allowed


def _assigned(experiment: Experiment, assignment: ExperimentAssignment, *, created: bool = False) -> ExperimentDecision:
    variant = assignment.variant
    policy = experiment.control_policy if variant == "control" else experiment.treatment_policy
    version = experiment.control_version if variant == "control" else experiment.treatment_version
    return ExperimentDecision(experiment.experiment_id, DecisionReason.ASSIGNED,
                              assignment.assignment_id, variant, policy, version, created)


def _decide(
    session: Session, *, user_id: str, instant: datetime,
    candidates: dict[str | UUID, str | None], eligibility: Callable[[str], bool],
) -> ExperimentDecision | None:
    # READ COMMITTED gives the subsequent SELECT a fresh snapshot after a
    # competing request releases this user lock.
    known_user = _lock_user(session, user_id)
    reserved = _reservations(session, user_id) if known_user else []
    if len(reserved) > 1:
        raise ValueError("User has conflicting active experiment assignments")
    if reserved:
        experiment, assignment = reserved[0]
        reason = _unavailable(experiment, instant)
        if reason is not None:
            return ExperimentDecision(experiment.experiment_id, reason)
        if not _eligible(eligibility, experiment):
            return ExperimentDecision(experiment.experiment_id, DecisionReason.INELIGIBLE)
        return _assigned(experiment, assignment)

    names = [key for key in candidates if isinstance(key, str)]
    ids = [key for key in candidates if isinstance(key, UUID)]
    rows = session.exec(select(Experiment).where(
        Experiment.name.in_(names) | Experiment.experiment_id.in_(ids)
    ).order_by(Experiment.experiment_id).with_for_update(read=True)).all()
    by_key = {key: row for row in rows for key in (row.name, row.experiment_id)}
    decision = None
    for key, treatment in candidates.items():
        experiment = by_key.get(key)
        if experiment is None or (treatment is not None and treatment != experiment.treatment_policy):
            if isinstance(key, UUID):
                decision = ExperimentDecision(key, DecisionReason.NOT_FOUND)
            continue
        reason = _unavailable(experiment, instant)
        if reason is None:
            if not _eligible(eligibility, experiment):
                reason = DecisionReason.INELIGIBLE
            elif not known_user:
                reason = DecisionReason.UNKNOWN_USER
            elif not below_allocation(assignment_bucket(experiment.experiment_id, user_id, "enrollment"),
                                      experiment.traffic_allocation):
                reason = DecisionReason.NOT_ENROLLED
        if reason is not None:
            decision = ExperimentDecision(experiment.experiment_id, reason)
            continue
        assignment, created = _get_or_create(session, ExperimentAssignmentCreate(
            experiment_id=experiment.experiment_id, user_id=user_id,
            variant=assigned_variant(experiment.experiment_id, user_id, experiment.treatment_allocation),
            assigned_at=instant,
        ))
        return _assigned(experiment, assignment, created=created)
    return decision


def decide(data: ExperimentDecisionRequest, *,
           eligibility: Callable[[str], bool] | None = None) -> ExperimentDecision:
    """Decide for one candidate while honoring reservations across experiments."""
    validated = ExperimentDecisionRequest.model_validate(data)

    def allowed(policy: str) -> bool:
        return validated.eligible if eligibility is None else eligibility(policy)

    result = run(lambda session: _decide(
        session, user_id=validated.user_id, instant=validated.now,
        candidates={validated.experiment_id: None}, eligibility=allowed,
    ))
    assert result is not None  # An explicit UUID always produces a decision.
    return result


def decide_ordered(*, user_id: str, instant: datetime, declarations: dict[str, str],
                   eligibility: Callable[[str], bool]) -> ExperimentDecision | None:
    """Resolve declared names in order and commit at most one assignment."""
    return run(lambda session: _decide(
        session, user_id=user_id, instant=instant, candidates=declarations, eligibility=eligibility,
    ))
