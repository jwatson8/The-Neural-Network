"""Backfill missing movie certifications, then periodically enrich new catalog rows."""
import argparse
from datetime import UTC, datetime, timedelta
import json
import logging
import os
import time

from sqlalchemy import func, or_, select, update

from src.catalog.certifications import MovieAPI, LookupFailure, extract_us_certification, lookup_template
from src.database.database import get_engine
from src.database.models import Movie

LOGGER = logging.getLogger(__name__)


def status(engine):
    with engine.connect() as connection:
        counts = dict(connection.execute(select(Movie.us_certification, func.count())
                                          .group_by(Movie.us_certification)).all())
    unknown = counts.pop(None, 0)
    return dict(total_movies=sum(counts.values()) + unknown, known=sum(counts.values()),
                unknown=unknown, by_us_certification=counts)


def backfill_pass(engine, api, *, batch_size=100, limit=None, retry_hours=24, now=None):
    """Keyset pagination; no database transaction is held during network calls.

    Fill only unknown values, preserving known/manual certifications and all
    other movie metadata. A successful lookup without a certificate remains NULL
    and is retried after the cooldown. Transport/shape failures aren't checked.
    """
    if not 1 <= batch_size <= 200 or (limit is not None and limit < 1) or retry_hours < 1:
        raise ValueError('Invalid backfill batch, limit or retry interval')
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=retry_hours)
    cursor = ''
    counts = dict(requested=0, updated=0, certified=0, unknown=0, failed=0)
    while limit is None or counts['requested'] < limit:
        size = batch_size if limit is None else min(batch_size, limit - counts['requested'])
        statement = select(Movie.movie_id).where(
            Movie.movie_id > cursor, Movie.us_certification.is_(None),
            or_(Movie.certification_checked_at.is_(None), Movie.certification_checked_at < cutoff)
        ).order_by(Movie.movie_id).limit(size)
        with engine.connect() as connection:
            ids = list(connection.execute(statement).scalars())
        if not ids:
            break
        cursor = ids[-1]
        counts['requested'] += len(ids)
        try:
            payloads = api.fetch(ids)
            if set(payloads) != set(ids):
                raise ValueError('Incomplete movie API batch')
        except Exception as error:
            # Exception messages can contain URLs/credentials; log only type/count.
            counts['failed'] += len(ids)
            LOGGER.warning('certification_batch_failed movies=%d error_type=%s', len(ids), type(error).__name__)
            if isinstance(error, LookupFailure) and error.status == 429:
                break  # Pause until the next pass instead of hammering a rate-limited API.
            continue
        ratings = {}
        for identifier, movie in payloads.items():
            try:
                ratings[identifier] = extract_us_certification(movie) if movie is not None else None
            except ValueError:
                counts['failed'] += 1
        # One short write transaction per batch; failures on individual metadata
        # records do not discard other valid certifications in this batch.
        with engine.begin() as connection:
            for identifier, rating in ratings.items():
                result = connection.execute(update(Movie).where(
                    Movie.movie_id == identifier, Movie.us_certification.is_(None)
                ).values(us_certification=rating, certification_source='course_api', certification_checked_at=now))
                if result.rowcount:
                    counts['updated'] += 1
                    counts['certified' if rating else 'unknown'] += 1
        LOGGER.info('certification_progress %s', json.dumps(counts, sort_keys=True))
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--status', action='store_true', help='Read-only counts, without contacting the movie API')
    parser.add_argument('--once', action='store_true', help='Make one pass and exit; failures return exit code 1')
    parser.add_argument('--limit', type=int, help='Maximum movie lookups per pass, for a small live trial')
    parser.add_argument('--batch-size', type=int, default=int(os.getenv('MOVIE_CERTIFICATION_BATCH_SIZE', '100')))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    engine = get_engine()
    if args.status:
        print(json.dumps(status(engine), sort_keys=True))
        return
    interval = float(os.getenv('MOVIE_API_REQUEST_INTERVAL_SECONDS', '1'))
    poll = float(os.getenv('MOVIE_CERTIFICATION_POLL_SECONDS', '300'))
    if interval < .1 or poll < 30:
        raise ValueError('Request interval must be at least 0.1s; poll interval at least 30s')
    api = MovieAPI(lookup_template(), token=os.getenv('MOVIE_API_BEARER_TOKEN') or os.getenv('USER_API_BEARER_TOKEN', ''),
                   interval=interval)
    while True:
        result = backfill_pass(engine, api, batch_size=args.batch_size, limit=args.limit)
        print(json.dumps({'backfill': result, 'catalog': status(engine)}), flush=True)
        if args.once:
            raise SystemExit(1 if result['failed'] else 0)
        time.sleep(poll)


if __name__ == '__main__':
    main()
