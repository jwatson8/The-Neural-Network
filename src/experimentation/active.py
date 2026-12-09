"""The declared experiment: which experiment should be running, and its deploy-time sync.

``deployment/experiment.json`` names the one experiment that should be running::

    {"name": "women-popularity-boost", "treatment": "women_popularity_boost",
     "traffic_allocation": "1", "treatment_allocation": "0.5"}

``{"name": null}`` declares no experiment. Switching experiments is a change to that
file. On every deploy, ``python -m src.experimentation.active sync`` (the
``experiment-sync`` compose job, which must succeed before the API starts):

1. Builds the declared experiment row for the pinned model and validates it
   against any existing row of the same name. A different policy, version or
   allocation under the same name stops the deploy: declare a new name instead.
2. Completes every other running or paused experiment and appends its final
   report. A report failure is logged, not fatal; regenerate it with report_cli.
3. Creates the declared experiment (running from now) if it does not exist,
   resumes it if paused, and otherwise leaves it unchanged, so reruns are safe.

The API reads the same file and serves the experiment of that name.
"""

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from src.database.interactions import experiments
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
    return parse_spec(json.loads(Path(path).read_text(encoding='utf-8')))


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


def _all_experiments() -> list:
    rows, offset = [], 0
    while page := experiments.list_records(offset=offset, limit=1000):
        rows.extend(page)
        offset += len(page)
    return rows


def _mismatches(row, want: dict) -> list[str]:
    return [field for field, value in want.items()
            if (Decimal(str(getattr(row, field))) != value if isinstance(value, Decimal)
                else getattr(row, field) != value)]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def sync(spec: ExperimentSpec, model_version: str | None, *, now: datetime | None = None,
         report: Callable[..., object] | None = None) -> dict:
    """Make the database match the declared experiment; return what changed."""
    now = now or datetime.now(UTC)
    if report is None:
        from src.experimentation.reporting import generate_report as report
    want = None
    existing = None
    if spec.name is not None:
        if not model_version:
            raise SyncError('a declared experiment needs the pinned model version')
        want = declared_row(spec, model_version)
        existing = experiments.get_by_name(spec.name)
        if existing is not None:
            mismatched = _mismatches(existing, want)
            if mismatched:
                raise SyncError(f'experiment {spec.name!r} already exists with different {mismatched}; '
                                'declare a new name for a changed experiment')
            if existing.status in ('completed', 'aborted'):
                raise SyncError(f'experiment {spec.name!r} is {existing.status} and cannot reopen; '
                                'declare a new name')

    summary = {'declared': spec.name, 'ended': [], 'reports_failed': [], 'action': 'none'}
    for row in _all_experiments():
        if row.status not in ACTIVE_STATUSES or row.name == spec.name:
            continue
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

    if want is None:
        return summary
    if existing is None:
        created = experiments.create(ExperimentCreate(status='running', starts_at=now, **want))
        summary.update(action='created', experiment_id=str(created.experiment_id))
    elif existing.status in ('paused', 'draft'):
        experiments.transition(ExperimentLifecycleUpdate(
            experiment_id=existing.experiment_id, status='running', occurred_at=now))
        summary.update(action='started', experiment_id=str(existing.experiment_id))
    else:
        summary.update(action='unchanged', experiment_id=str(existing.experiment_id))
    return summary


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
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if os.getenv('EXPERIMENTS_ENABLED') != 'true':
        print('experiment_sync skipped: EXPERIMENTS_ENABLED is not true')
        return 0
    try:
        spec = load_spec(args.spec)
        control = os.getenv('CONTROL_MODEL_VERSION') or None
        treatment = os.getenv('TREATMENT_MODEL_VERSION') or None
        print(f'experiment_sync declared={spec.name} treatment={spec.treatment} '
              f'control_model={control} treatment_model={treatment}')
        if spec.name is not None and (control is None or control != treatment):
            raise SyncError('CONTROL_MODEL_VERSION and TREATMENT_MODEL_VERSION must both be set '
                            'and equal: both arms serve the same model')
        print('experiment_sync ' + json.dumps(sync(spec, control), sort_keys=True))
    except (SyncError, ValueError, OSError) as error:
        print(f'experiment_sync failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
