"""Per-bucket popularity-route precision@20 inputs by gender for monitoring.

A monitoring bucket ``[start, end)`` scores serves made ``lag_hours`` earlier,
``[start - lag, end - lag)``, so each serve has had the full ``lag_hours`` to
collect ratings. A hit is a recommended movie the user rated ``good_rating`` or
higher after the serve and within ``lag_hours`` of it. Only the production
popularity route is scored (``model_route = 'popularity_fallback'``), so
experiment treatments such as ``women_boost:popularity_fallback`` are excluded.
Users without a recorded gender are left out.
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel import Session, select

from src.database.interactions._shared import run
from src.database.models import RecommendationServe, User, UserMovieHistory

__all__ = ["ROUTE", "aggregate"]

ROUTE = "popularity_fallback"
_GENDER_PREFIX = {"F": "women", "M": "men"}


def _empty_counts() -> dict[str, int]:
    return {
        f"{prefix}_{name}_count": 0
        for prefix in _GENDER_PREFIX.values()
        for name in ("serve", "hit")
    }


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _bucket_start(value: datetime, bucket_seconds: int) -> datetime:
    epoch_seconds = int(_utc(value).timestamp())
    return datetime.fromtimestamp(epoch_seconds - epoch_seconds % bucket_seconds, tz=UTC)


def _portable_aggregate(
    session: Session, *, start: datetime, end: datetime, bucket_minutes: int,
    lag_hours: int, good_rating: int,
) -> list[dict[str, Any]]:
    lag = timedelta(hours=lag_hours)
    buckets: dict[datetime, dict[str, int]] = defaultdict(_empty_counts)
    serves = session.exec(
        select(RecommendationServe, User.gender)
        .join(User, User.user_id == RecommendationServe.user_id)
        .where(
            RecommendationServe.served_at >= start - lag,
            RecommendationServe.served_at < end - lag,
            RecommendationServe.model_route == ROUTE,
            User.gender.in_(tuple(_GENDER_PREFIX)),
        )
    ).all()
    for serve, gender in serves:
        served_at = _utc(serve.served_at)
        movie_ids = [item["movie_id"] for item in serve.recommendations]
        ratings = session.exec(
            select(UserMovieHistory.last_recorded_rating_at).where(
                UserMovieHistory.user_id == serve.user_id,
                UserMovieHistory.movie_id.in_(movie_ids),
                UserMovieHistory.latest_rating >= good_rating,
            )
        ).all()
        hits = sum(
            1 for rated_at in ratings
            if rated_at is not None and served_at < _utc(rated_at) <= served_at + lag
        )
        counts = buckets[_bucket_start(served_at + lag, bucket_minutes * 60)]
        prefix = _GENDER_PREFIX[gender]
        counts[f"{prefix}_serve_count"] += 1
        counts[f"{prefix}_hit_count"] += hits
    return [
        {"bucket_start": bucket_start, **counts}
        for bucket_start, counts in sorted(buckets.items())
    ]


_POSTGRES_SQL = """
WITH serves AS (
    SELECT s.request_id, s.user_id, s.served_at, s.recommendations, u.gender
    FROM recommendation_serves AS s
    JOIN users AS u ON u.user_id = s.user_id
    WHERE s.served_at >= :serve_start AND s.served_at < :serve_end
      AND s.model_route = :route
      AND u.gender IN ('F', 'M')
),
hits AS (
    SELECT serves.request_id, COUNT(history.movie_id) AS hit_count
    FROM serves
    CROSS JOIN LATERAL jsonb_array_elements(serves.recommendations) AS item(value)
    LEFT JOIN user_movie_history AS history
        ON history.user_id = serves.user_id
        AND history.movie_id = item.value ->> 'movie_id'
        AND history.latest_rating >= :good_rating
        AND history.last_recorded_rating_at > serves.served_at
        AND history.last_recorded_rating_at
            <= serves.served_at + make_interval(hours => :lag_hours)
    GROUP BY serves.request_id
)
SELECT
    date_bin(
        make_interval(mins => :bucket_minutes),
        serves.served_at + make_interval(hours => :lag_hours),
        TIMESTAMPTZ '1970-01-01 00:00:00+00'
    ) AS bucket_start,
    COUNT(*) FILTER (WHERE serves.gender = 'F')::bigint AS women_serve_count,
    COALESCE(SUM(hits.hit_count) FILTER (WHERE serves.gender = 'F'), 0)::bigint
        AS women_hit_count,
    COUNT(*) FILTER (WHERE serves.gender = 'M')::bigint AS men_serve_count,
    COALESCE(SUM(hits.hit_count) FILTER (WHERE serves.gender = 'M'), 0)::bigint
        AS men_hit_count
FROM serves
LEFT JOIN hits ON hits.request_id = serves.request_id
GROUP BY 1
ORDER BY 1
"""


def _postgres_aggregate(
    session: Session, *, start: datetime, end: datetime, bucket_minutes: int,
    lag_hours: int, good_rating: int,
) -> list[dict[str, Any]]:
    lag = timedelta(hours=lag_hours)
    rows = session.execute(
        text(_POSTGRES_SQL),
        {
            "serve_start": start - lag,
            "serve_end": end - lag,
            "route": ROUTE,
            "good_rating": good_rating,
            "lag_hours": lag_hours,
            "bucket_minutes": bucket_minutes,
        },
    ).mappings()
    return [dict(row) for row in rows]


def aggregate(
    *, start: datetime, end: datetime, bucket_minutes: int, lag_hours: int,
    good_rating: int,
) -> list[dict[str, Any]]:
    """Count popularity-route serves and hits by gender per monitoring bucket.

    Returns one row per non-empty bucket with ``bucket_start`` and
    ``women_serve_count``, ``women_hit_count``, ``men_serve_count`` and
    ``men_hit_count``.
    """

    def query(session: Session) -> list[dict[str, Any]]:
        implementation = (
            _postgres_aggregate
            if session.get_bind().dialect.name == "postgresql"
            else _portable_aggregate
        )
        return implementation(
            session, start=start, end=end, bucket_minutes=bucket_minutes,
            lag_hours=lag_hours, good_rating=good_rating,
        )

    return run(query)
