"""Age-based content filtering shared by every serving route.

Unknown ages are served as under 13. Movies without a recognized US
certification (NULL, NR, unrated, or not yet backfilled) are blocked for minors.
"""

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from threading import Lock

import numpy as np

from src.database.interactions import movies

LOGGER = logging.getLogger(__name__)

UNDER_13 = 'under_13'
TEEN = '13_17'
ADULT = 'adult'
BRACKETS = (UNDER_13, TEEN, ADULT)

ALLOWED_CERTIFICATIONS = {
    UNDER_13: frozenset({'G', 'PG'}),
    TEEN: frozenset({'G', 'PG', 'PG-13'}),
}

CERTIFICATION_READ_BATCH = 500


def age_bracket(age: int | None) -> str:
    """Map an age to a serving bracket; unknown ages get the strictest bracket."""
    if age is None or age < 13:
        return UNDER_13
    if age < 18:
        return TEEN
    return ADULT


def read_certifications(movie_ids: Iterable[str]) -> dict[str, str | None]:
    """Read US certifications for any number of movies, 500 IDs per query."""
    ids = list(dict.fromkeys(movie_ids))
    result = {}
    for start in range(0, len(ids), CERTIFICATION_READ_BATCH):
        result.update(movies.get_us_certifications(ids[start:start + CERTIFICATION_READ_BATCH]))
    return result


class CertificationIndex:
    """Cache, per loaded model catalog, which movies each minor bracket may not see.

    Entries refresh after ``ttl_seconds`` so a certification backfill that runs
    while the service is up takes effect without a restart. If a refresh fails,
    the previous masks stay in use; with no previous masks the error propagates.
    """

    def __init__(
        self,
        reader: Callable[[list[str]], Mapping[str, str | None]] = read_certifications,
        *,
        ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        capacity: int = 8,
    ):
        self._reader = reader
        self._ttl = ttl_seconds
        self._clock = clock
        self._capacity = capacity
        self._lock = Lock()
        # id(catalog list) -> (catalog list kept alive, loaded_at, masks)
        self._entries: dict[int, tuple[list, float, dict[str, np.ndarray]]] = {}

    def blocked(self, model: Mapping, bracket: str) -> np.ndarray | None:
        """Return a boolean mask of catalog positions blocked for ``bracket``."""
        if bracket not in BRACKETS:
            raise ValueError(f'Unknown age bracket: {bracket!r}')
        if bracket == ADULT:
            return None
        return self._masks(model)[bracket]

    def apply(self, model: Mapping, bracket: str, scores: np.ndarray) -> np.ndarray:
        """Set blocked catalog positions to -inf in place and return ``scores``."""
        mask = self.blocked(model, bracket)
        if mask is not None:
            scores[mask] = -np.inf
        return scores

    def _masks(self, model: Mapping) -> dict[str, np.ndarray]:
        catalog = model['movies']
        key = id(catalog)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] is catalog and now - entry[1] < self._ttl:
                return entry[2]
        try:
            masks = self._build(catalog)
        except Exception as error:
            if entry is not None and entry[0] is catalog:
                LOGGER.warning('certification_refresh_failed error_type=%s', type(error).__name__)
                return entry[2]
            raise
        with self._lock:
            self._entries[key] = (catalog, now, masks)
            while len(self._entries) > self._capacity:
                oldest = min(self._entries, key=lambda item: self._entries[item][1])
                del self._entries[oldest]
        return masks

    def _build(self, catalog: list) -> dict[str, np.ndarray]:
        ids = [str(movie['movie_id']) for movie in catalog]
        certifications = self._reader(ids)
        values = [certifications.get(movie_id) for movie_id in ids]
        rated = sum(value is not None for value in values)
        LOGGER.info('certifications_loaded catalog=%d rated=%d', len(ids), rated)
        return {
            bracket: np.array([value not in allowed for value in values], dtype=bool)
            for bracket, allowed in ALLOWED_CERTIFICATIONS.items()
        }


DEFAULT_CERTIFICATIONS = CertificationIndex()
