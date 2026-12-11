# Experiment Manager

The manager returns up to one persistent experiment assignment per request.
It is disabled by default. Flask uses the ordered deployment declaration described
in the [service README](../service/README.md#experiment-serving).

## Interface

```python
from src.experimentation.manager import ExperimentManager

manager = ExperimentManager(enabled=True)
decision = manager.decide(
    experiment_id=experiment_id,
    user_id=user_id,
    eligible=True,
)
if decision.assigned:
    assignment_id = decision.assignment_id
    variant = decision.variant
    policy, version = decision.policy, decision.version
```

`ExperimentDecision` is immutable and includes a `DecisionReason`, assignment ID,
variant, policy/version, and `newly_assigned`. Unassigned decisions have no policy
or assignment reference. Disabled calls make no database connection. Database
errors propagate so serving can fall back. Users must already exist.
`decide_ordered(declarations=..., user_id=..., eligibility=...)` resolves experiment
rows at request time and takes a callback that returns eligibility for a treatment
policy. With no existing reservation, it checks declarations in order and stops
at the first eligible experiment whose traffic bucket admits the user. The
single-ID interface above remains available. Both accept an optional timezone-aware
`now` for reproducible evaluation.

## Enrollment and Persistence

Only `running` experiments with a configured start and `starts_at <= now < ends_at`
are active; a missing end means no expiry. Draft, paused, completed, aborted,
unscheduled, future, expired, ineligible, and unknown-user requests do not enroll.

Traffic allocation is the enrolled share of eligible users. Treatment allocation
is the treatment share of enrolled users. Canonical UTF-8 JSON tuples containing
`experiment-assignment-v1`, experiment UUID, purpose, and the exact user ID are
hashed with SHA-256. Separate enrollment/variant purposes prevent correlated splits.
Integer comparisons implement exact half-open thresholds without float rounding.
Zero enrolls nobody; one enrolls everyone. Membership expands monotonically when
traffic increases. Ratios describe expected populations, not exact quotas.

Stored assignments take precedence over new hash predictions or changed thresholds.
Running and paused assignments reserve a user across experiments. Pausing, expiry,
or losing eligibility suppresses experimental serving and keeps the reservation.
Resume reuses the UUID and variant. Only completion or abortion releases the
reservation, leaving the row available for historical attribution.

`experiment_assignments.get_or_create()` uses the unique experiment/user key and
`ON CONFLICT DO NOTHING`, then reads the winning row in the same transaction.
It returns `(assignment, created)` and never overwrites a conflicting assignment.
Under PostgreSQL READ COMMITTED, the assignment transaction locks the user row
before querying reservations. It holds shared experiment locks through commit.
Lifecycle transitions take exclusive locks on the experiment row. Different users
can enroll independently, and SQLite tests cover sequential behavior only.
Requests whose decision already committed may finish serving after a lifecycle
change. Exposure logging reflects the policy actually served.

## Lifecycle

`experiments.transition(ExperimentLifecycleUpdate(...))` permits draft to running
or aborted; running to paused, completed, or aborted; paused to running, completed,
or aborted. Repeating a status is a no-op. Completed/aborted experiments cannot
reopen. Running requires a start and a nonexpired end, if present; scheduling a
future start is supported. Transition timestamps must be aware and cannot move
`updated_at` backward. No automatic activation or expiry updates are performed.

Policy, version, hash contract and eligibility definitions must stay fixed once
an experiment starts. No configuration-update API is provided. Use a new experiment
for a policy change. Existing schema defaults remain draft and zero traffic.

## Tests and Serving Integration

Run pure and isolated database tests from the repository root:

```sh
python -m pytest src/tests/test_experiment_assignment.py src/database/tests
```

Concurrent PostgreSQL tests reuse the disposable local cluster described in the
[database README](../database/README.md); set `M3_TEST_POSTGRES_BIN_DIR` and allow
Unix sockets when using pytest-socket. No test connects to an existing database.

Flask resolves configured experiments at request time with the existing enable
flag, injectable eligibility, and assignment-linked serve logging.
An opt-in [cost-aware Treatment](cost_aware_reranking.md) now covers all three
existing scoring paths. Model hosting, live parameter/cohort approval and cold-start
profile/version coordination remain team integration dependencies. Assignment is not proof
of exposure or client delivery; see the service attribution contract.

## Statistical Reports

[Experiment reporting](reporting.md) provides assignment-based user-level cost,
conditional rating and participation analyses, explicit JSONB persistence and a
disabled-by-default one-shot worker. Actual ledger charges are separate from
catalog ranking prices. Reports disclose missing ingestion evidence and do not
claim live results from offline diagnostics.
