"""Popularity-route precision@20 inputs by gender for completed monitoring buckets."""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from src.database.interactions import gender_fairness_counts
from src.monitoring.buckets import utc_datetime
from src.monitoring.schemas import (
    EvaluationWindow,
    GenderFairnessSummary,
    MonitoringConfig,
)

Aggregate = Callable[..., list[dict[str, Any]]]


def calculate_gender_fairness_buckets(
    windows: list[EvaluationWindow],
    config: MonitoringConfig,
    *,
    aggregate: Aggregate | None = None,
) -> dict[datetime, GenderFairnessSummary]:
    """Count serves and hits by gender for each window.

    Each window scores serves made ``fairness_rating_hours`` earlier. Grafana
    sums the buckets into a rolling 24-hour precision@20 per gender and the
    relative gap between them. Windows with no serves keep zero counts.
    """
    if not windows:
        return {}
    starts = {window.start for window in windows}
    rows = (aggregate or gender_fairness_counts.aggregate)(
        start=min(starts),
        end=max(window.end for window in windows),
        bucket_minutes=config.bucket_minutes,
        lag_hours=config.fairness_rating_hours,
        good_rating=config.fairness_good_rating,
    )
    fields = set(GenderFairnessSummary.model_fields)
    summaries = {start: GenderFairnessSummary() for start in starts}
    for row in rows:
        bucket_start = utc_datetime(row["bucket_start"])
        if bucket_start in starts:
            summaries[bucket_start] = GenderFairnessSummary(
                **{key: int(value) for key, value in row.items() if key in fields}
            )
    return summaries
