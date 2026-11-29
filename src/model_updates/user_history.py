"""Bounded pre-cutoff histories, retaining movie preferences rather than minutes."""
import hashlib
import logging
import time

from sqlmodel import select

from src.database.models import StreamEvent
from src.model.routing import MIN_SVD_MOVIES

LOGGER = logging.getLogger(__name__)


def compact(rows, movie_limit):
    """Rows are newest first. Keep the latest observed rating, else one watch.

    Choose movies by most recent interaction, but keep searching the bounded raw
    prefix for a rating on each chosen movie. A later watch must not erase a
    rating, matching fit()'s preference semantics. Returned rows are real inputs.
    """
    chosen, ratings = {}, {}
    for row in rows:
        if row.event_type not in ('watch', 'rating') or not row.movie_id:
            continue
        movie = row.movie_id
        if movie not in chosen and len(chosen) < movie_limit:
            chosen[movie] = row
        if movie in chosen and row.event_type == 'rating' and movie not in ratings:
            ratings[movie] = row
    return [ratings.get(movie, row) for movie, row in chosen.items()]


def collect(session, seed, cutoff, budget, user_limit=5000, movie_limit=20, scan_limit=3000):
    """No held-out IDs/ratings are used to choose the training cohort.

    Each query uses the existing (user_id, event_time) index and reads at most
    scan_limit+1 rows. The total retained history cannot exceed budget. The raw
    scan is bounded too; we do not claim to recover every lifetime interaction.
    """
    if min(budget, user_limit, movie_limit, scan_limit) < 1:
        raise ValueError('History limits must be positive')
    started = time.perf_counter()
    population = {row.user_id for row in seed if row.event_type in ('watch', 'rating')}
    users = sorted(population, key=lambda user: hashlib.sha256(user.encode()).digest())[:min(user_limit, budget)]
    per_user = min(movie_limit, budget // len(users)) if users else movie_limit
    output, scanned, capped_scans, full_movie_budgets, svd_users = [], 0, 0, 0, 0
    for index, user in enumerate(users, 1):
        query = (select(StreamEvent).where(
            StreamEvent.user_id == user, StreamEvent.event_time < cutoff,
            StreamEvent.stored_at < cutoff, StreamEvent.event_type.in_(('watch', 'rating')))
            .order_by(StreamEvent.event_time.desc(), StreamEvent.event_id.desc()).limit(scan_limit + 1))
        rows = session.exec(query).all()
        capped_scans += len(rows) > scan_limit
        rows = rows[:scan_limit]
        scanned += len(rows)
        selected = compact(rows, per_user)
        full_movie_budgets += len(selected) == per_user
        svd_users += len(selected) >= MIN_SVD_MOVIES
        output.extend(row.model_dump(mode='json') for row in selected)
        if index % 500 == 0:
            LOGGER.info('history_sampling users_processed=%s retained_interactions=%s', index, len(output))
    metadata = dict(cohort_population_users=len(population), selected_users=len(users),
        selection='Lowest SHA256(user_id) among users in the eligible pre-day seed; no held-out selection',
        user_limit=user_limit, movie_limit=per_user, raw_scan_limit_per_user=scan_limit,
        raw_rows_scanned=scanned, users_with_capped_scan=capped_scans,
        users_filling_movie_budget=full_movie_budgets, users_with_at_least_10_movies=svd_users,
        retained_interactions=len(output), seconds=time.perf_counter() - started,
        history_window='Available pre-cutoff history, bounded by the newest raw records per user',
        preference_rule='Latest rating in the retained scan for each selected movie, else latest watch')
    return output, metadata
