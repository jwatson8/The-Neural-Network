"""Typed, opt-in experiment eligibility and persistent assignment decisions."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from src.database.interactions import experiment_assignments
from src.database.schemas import ExperimentDecisionContext, ExperimentDecisionRequest
from src.experimentation.active import ExperimentSpec, validate_declarations
from src.experimentation.decisions import DecisionReason, ExperimentDecision

__all__ = ["ExperimentManager", "ExperimentDecision", "DecisionReason"]


@dataclass(frozen=True)
class ExperimentManager:
    """Opt-in manager for up to one assignment per user.

    Disabled decisions never connect to the database. Eligibility is supplied by
    the caller; the manager does not fetch profiles or select/serve models.
    Database errors propagate so serving can choose its fallback policy.
    """

    enabled: bool = False

    def __post_init__(self):
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")

    def decide(
        self, *, experiment_id: UUID, user_id: str, eligible: bool | Callable[[str], bool],
        now: datetime | None = None,
    ) -> ExperimentDecision:
        """Return a typed decision after committing any new assignment.

        now is an aware evaluation timestamp, defaulting to the current UTC time.
        A callback evaluates the selected or reserved experiment's treatment policy.
        A boolean supplies a policy-independent eligibility decision.
        """
        policy_check = eligible if callable(eligible) else None
        request = ExperimentDecisionRequest(experiment_id=experiment_id, user_id=user_id,
            eligible=True if policy_check is not None else eligible,
            now=datetime.now(UTC) if now is None else now)
        if not self.enabled:
            return ExperimentDecision(request.experiment_id, DecisionReason.DISABLED)
        return experiment_assignments.decide(request, eligibility=policy_check)

    def decide_ordered(
        self, *, declarations: Sequence[ExperimentSpec], user_id: str,
        eligibility: Callable[[str], bool], now: datetime | None = None,
    ) -> ExperimentDecision | None:
        """Resolve current experiment rows in declaration priority order."""
        validate_declarations(declarations)
        request = ExperimentDecisionContext(
            user_id=user_id, now=datetime.now(UTC) if now is None else now)
        if not self.enabled or not declarations:
            return None
        return experiment_assignments.decide_ordered(
            user_id=request.user_id, instant=request.now,
            declarations={spec.name: spec.treatment for spec in declarations},
            eligibility=eligibility,
        )
