"""Ordered experiment declarations, transactional deployment sync and explicit ending."""

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from sqlmodel import Session, select

from src.database.interactions import experiments
from src.database.interactions._shared import run
from src.database.models import Experiment
from src.database.schemas import ExperimentCreate, ExperimentLifecycleUpdate

LOGGER = logging.getLogger(__name__)

SPEC_PATH = Path(__file__).resolve().parents[2] / 'deployment' / 'experiment.json'
CONTROL_POLICY = 'legacy+age_filter_v1'
COST_AWARE = 'cost_aware_rerank'
WOMEN_BOOST = 'women_popularity_boost'
TREATMENTS = (COST_AWARE, WOMEN_BOOST)
ACTIVE_STATUSES = ('running', 'paused')


class SyncError(RuntimeError):
    """The declared experiment cannot be reached safely; the deploy must stop."""


@dataclass(frozen=True)
class ExperimentSpec:
    name: str | None
    treatment: str | None = None
    traffic_allocation: Decimal = Decimal('1')
    treatment_allocation: Decimal = Decimal('0.5')


def _allocation(value, field) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f'{field} must be a decimal string')
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f'{field} must be a decimal string') from None
    if not result.is_finite() or not 0 <= result <= 1:
        raise ValueError(f'{field} must be between 0 and 1')
    return result


def parse_spec(payload: object) -> ExperimentSpec:
    if not isinstance(payload, dict) or 'name' not in payload:
        raise ValueError('experiment file must be a JSON object with a "name"')
    name = payload['name']
    if name is None:
        if set(payload) != {'name'}:
            raise ValueError('a file declaring no experiment must contain only {"name": null}')
        return ExperimentSpec(None)
    allowed = {'name', 'treatment', 'traffic_allocation', 'treatment_allocation'}
    if set(payload) - allowed:
        raise ValueError(f'unknown experiment fields: {sorted(set(payload) - allowed)}')
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        raise ValueError('experiment name must be a nonblank string of at most 255 characters')
    if payload.get('treatment') not in TREATMENTS:
        raise ValueError(f'treatment must be one of {list(TREATMENTS)}')
    return ExperimentSpec(name, payload['treatment'],
                          _allocation(payload.get('traffic_allocation', '1'), 'traffic_allocation'),
                          _allocation(payload.get('treatment_allocation', '0.5'), 'treatment_allocation'))


def load_spec(path: Path = SPEC_PATH) -> ExperimentSpec:
    specs = load_declarations(path)
    if len(specs) > 1:
        raise ValueError("Expected at most one experiment declaration")
    return specs[0] if specs else ExperimentSpec(None)


def validate_declarations(specs: Sequence[ExperimentSpec]) -> None:
    names = set()
    for spec in specs:
        if not isinstance(spec, ExperimentSpec) or spec.name is None:
            raise ValueError("Each declaration must name an experiment")
        parse_spec({
            "name": spec.name, "treatment": spec.treatment,
            "traffic_allocation": str(spec.traffic_allocation),
            "treatment_allocation": str(spec.treatment_allocation),
        })
        if spec.name in names:
            raise ValueError(f"Duplicate experiment declaration: {spec.name!r}")
        names.add(spec.name)


def parse_declarations(payload: object) -> tuple[ExperimentSpec, ...]:
    """Accept an ordered experiments array or the legacy single declaration."""
    if isinstance(payload, dict) and "experiments" in payload:
        if set(payload) != {"experiments"} or not isinstance(payload["experiments"], list):
            raise ValueError('The ordered declaration must contain only an "experiments" array')
        specs = tuple(parse_spec(item) for item in payload["experiments"])
    else:
        spec = parse_spec(payload)
        specs = (spec,) if spec.name is not None else ()
    validate_declarations(specs)
    return specs


def load_declarations(path: Path = SPEC_PATH) -> tuple[ExperimentSpec, ...]:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate declaration field: {key!r}")
            result[key] = value
        return result

    return parse_declarations(json.loads(Path(path).read_text(encoding="utf-8"),
                                         object_pairs_hook=unique_object))


def treatment_version(treatment: str, model_version: str) -> str:
    """The Treatment version the API will serve for this model pin (default configs)."""
    if treatment == COST_AWARE:
        from src.experimentation.cost_reranking import CostAwareConfig, treatment_version as cost_version
        return cost_version(model_version, CostAwareConfig())
    if treatment == WOMEN_BOOST:
        from src.experimentation.women_boost import WomenBoostConfig, load_scores
        from src.experimentation.women_boost import treatment_version as boost_version
        return boost_version(model_version, WomenBoostConfig(), load_scores())
    raise ValueError(f'unknown treatment {treatment!r}')


def declared_row(spec: ExperimentSpec, model_version: str) -> dict:
    return dict(name=spec.name, control_policy=CONTROL_POLICY, control_version=model_version,
                treatment_policy=spec.treatment,
                treatment_version=treatment_version(spec.treatment, model_version),
                traffic_allocation=spec.traffic_allocation, treatment_allocation=spec.treatment_allocation)


def _mismatches(row, want: dict) -> list[str]:
    return [field for field, value in want.items()
            if (Decimal(str(getattr(row, field))) != value if isinstance(value, Decimal)
                else getattr(row, field) != value)]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def sync(spec: ExperimentSpec | Sequence[ExperimentSpec], model_version: str | None, *,
         now: datetime | None = None, report: Callable[..., object] | None = None) -> dict:
    """Validate and apply declarations atomically, leaving other experiments alone."""
    now = now or datetime.now(UTC)
    single = isinstance(spec, ExperimentSpec)
    specs = (() if spec.name is None else (spec,)) if single else tuple(spec)
    validate_declarations(specs)
    if specs and not model_version:
        raise SyncError("Declared experiments need the pinned model version")
    if not specs:
        return {"declared": None if single else [], "ended": [], "reports_failed": [], "action": "none"}
    wanted = {item.name: declared_row(item, model_version) for item in specs}

    def operation(session: Session) -> list[dict]:
        rows = session.exec(select(Experiment).where(Experiment.name.in_(wanted))
                            .order_by(Experiment.experiment_id).with_for_update()).all()
        existing = {row.name: row for row in rows}
        for name, row in existing.items():
            mismatched = _mismatches(row, wanted[name])
            if mismatched:
                raise SyncError(f"experiment {name!r} already exists with different {mismatched}; "
                                "declare a new name for a changed experiment")

        results = []
        for name, values in wanted.items():
            row = existing.get(name)
            if row is None:
                row = experiments._create(session, ExperimentCreate(status="running", starts_at=now, **values))
                action = "created"
            elif row.status in ("completed", "aborted"):
                LOGGER.warning("declared_experiment_already_ended name=%s status=%s", name, row.status)
                action = "already_ended"
            elif row.status == "draft":
                row = experiments._transition(session, ExperimentLifecycleUpdate(
                    experiment_id=row.experiment_id, status="running", occurred_at=now))
                action = "started"
            else:
                action = "unchanged"
            results.append({"name": name, "experiment_id": str(row.experiment_id), "action": action})
        return results

    results = run(operation)
    if single:
        return {"declared": spec.name, "ended": [], "reports_failed": [], **results[0]}
    return {"declared": list(wanted), "experiments": results, "ended": [], "reports_failed": [],
            "action": results[0]["action"] if len(results) == 1 else "synced"}


def _complete(row, now: datetime, report: Callable[..., object], summary: dict) -> None:
    """Mark one experiment completed and append its final report (failure is logged)."""
    experiments.transition(ExperimentLifecycleUpdate(
        experiment_id=row.experiment_id, status='completed', occurred_at=now))
    summary['ended'].append(row.name)
    LOGGER.info('experiment_completed name=%s experiment_id=%s', row.name, row.experiment_id)
    try:
        report(experiment_id=row.experiment_id, window_start=_utc(row.starts_at),
               window_end=now, persist=True)
    except Exception as error:
        summary['reports_failed'].append(row.name)
        LOGGER.warning('experiment_final_report_failed name=%s experiment_id=%s error_type=%s '
                       '(regenerate with src.experimentation.report_cli --persist)',
                       row.name, row.experiment_id, type(error).__name__)


def end(name: str, *, now: datetime | None = None, report: Callable[..., object] | None = None) -> dict:
    """End one running or paused experiment now; ending an ended one is a no-op."""
    now = now or datetime.now(UTC)
    if report is None:
        from src.experimentation.reporting import generate_report as report
    row = experiments.get_by_name(name)
    if row is None:
        raise SyncError(f'no experiment named {name!r}')
    summary = {'name': name, 'experiment_id': str(row.experiment_id), 'ended': [], 'reports_failed': []}
    if row.status in ('completed', 'aborted'):
        return summary | {'action': 'already_ended', 'status': row.status}
    if row.status not in ACTIVE_STATUSES:
        raise SyncError(f'experiment {name!r} is {row.status}; only running or paused experiments can end')
    _complete(row, now, report, summary)
    return summary | {'action': 'ended', 'status': 'completed'}


def resolve(path: Path = SPEC_PATH) -> tuple[UUID | None, str | None]:
    """Return the declared experiment's ID and Treatment, or (None, None) when none is usable."""
    spec = load_spec(path)
    if spec.name is None:
        return None, None
    row = experiments.get_by_name(spec.name)
    if row is None or row.treatment_policy != spec.treatment:
        LOGGER.error('declared_experiment_unavailable name=%s found=%s', spec.name, row is not None)
        return None, None
    return row.experiment_id, spec.treatment


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    run_sync = commands.add_parser('sync', help='Make the database match the declared experiment.')
    run_sync.add_argument('--spec', type=Path, default=SPEC_PATH)
    run_end = commands.add_parser('end', help='End the declared (or named) experiment now.')
    run_end.add_argument('--spec', type=Path, default=SPEC_PATH)
    run_end.add_argument('--name', help='Experiment to end (default: the one declared in the spec)')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if args.command == 'end':
        # Ending is always allowed, even with EXPERIMENTS_ENABLED off.
        try:
            name = args.name
            if name is None:
                specs = load_declarations(args.spec)
                if len(specs) != 1:
                    raise SyncError('pass --name unless exactly one experiment is declared')
                name = specs[0].name
            print('experiment_end ' + json.dumps(end(name), sort_keys=True))
        except (SyncError, ValueError, OSError) as error:
            print(f'experiment_end failed: {error}', file=sys.stderr)
            return 1
        return 0
    if os.getenv('EXPERIMENTS_ENABLED') != 'true':
        print('experiment_sync skipped: EXPERIMENTS_ENABLED is not true')
        return 0
    try:
        specs = load_declarations(args.spec)
        control = os.getenv('CONTROL_MODEL_VERSION') or None
        treatment = os.getenv('TREATMENT_MODEL_VERSION') or None
        print(f'experiment_sync declared={[spec.name for spec in specs]} '
              f'control_model={control} treatment_model={treatment}')
        if specs and (control is None or control != treatment):
            raise SyncError('CONTROL_MODEL_VERSION and TREATMENT_MODEL_VERSION must both be set '
                            'and equal: both arms serve the same model')
        print('experiment_sync ' + json.dumps(sync(specs, control), sort_keys=True))
    except (SyncError, ValueError, OSError) as error:
        print(f'experiment_sync failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
