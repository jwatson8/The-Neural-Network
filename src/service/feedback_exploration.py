"""One long-tail opportunity at rank 20, preserving safety and assigned experiments."""
import math
import secrets
from threading import Lock

import numpy as np

POLICY = 'popularity_tail_slot_v1'
HEAD_FRACTION = .20


class FeedbackExplorer:
    def __init__(self, enabled=False, *, draw=secrets.randbelow):
        if not isinstance(enabled, bool):
            raise ValueError('Feedback exploration enabled must be a boolean')
        self.enabled, self.draw = enabled, draw
        self._cache, self._lock = {}, Lock()

    def _catalog(self, model):
        catalog, popularity = model['movies'], model['popularity']
        key = (id(catalog), id(popularity))
        with self._lock:
            if key in self._cache:
                return self._cache[key][2:]
        ids = tuple(str(movie['movie_id']) for movie in catalog)
        scores = np.asarray(popularity, dtype=float)
        if scores.shape != (len(ids),) or not np.isfinite(scores).all() or len(set(ids)) != len(ids):
            raise ValueError('Invalid exploration catalog')
        ordered = sorted(range(len(ids)), key=lambda i: (-scores[i], ids[i]))
        size = min(len(ids), max(1, math.ceil(len(ids) * HEAD_FRACTION)))
        head = frozenset(ids[i] for i in ordered[:size])
        tail = tuple(i for i in ordered[size:])
        with self._lock:
            self._cache[key] = (catalog, popularity, ids, head, tail)
            while len(self._cache) > 8:
                self._cache.pop(next(iter(self._cache)))
        return ids, head, tail

    def apply(self, model, user_id, recommendations, *, route, blocked=None,
              excluded=(), assigned_experiment=False, recorded_user=True, age_bracket='adult'):
        original = tuple(recommendations)
        evidence = dict(policy=POLICY, enabled=self.enabled, applied=False, age_bracket=age_bracket)
        reason = ('disabled' if not self.enabled else
                  'unrecorded_user' if not recorded_user else
                  'assigned_experiment' if assigned_experiment else
                  'non_popularity_route' if route != 'popularity_fallback' else
                  'short_list' if len(original) != 20 else None)
        if reason:
            return original, {**evidence, 'reason': reason}
        ids, head, tail = self._catalog(model)
        if blocked is not None and np.asarray(blocked).shape != (len(ids),):
            raise ValueError('Exploration age mask does not match catalog')
        disallowed = set(excluded) | set(original)
        disallowed.update(ids[int(i)] for i in model['seen'].get(user_id, ()))
        pool = [ids[i] for i in tail if ids[i] not in disallowed
                and (blocked is None or not blocked[i])]
        if not pool:
            return original, {**evidence, 'reason': 'no_eligible_tail', 'pool_size': 0}
        selected = pool[self.draw(len(pool))]
        return original[:-1] + (selected,), dict(evidence, applied=True, reason='tail_slot',
            original_last_movie_id=original[-1], selected_movie_id=selected,
            position=20, pool_size=len(pool), conditional_probability=1 / len(pool),
            original_last_in_head=original[-1] in head, head_fraction=HEAD_FRACTION)
