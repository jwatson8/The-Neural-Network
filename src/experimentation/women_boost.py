"""Women's popularity boost: rerank the popularity fallback toward movies women rate highly.

The Treatment reorders the top of the existing popularity fallback for women only.
Each candidate's score becomes ``popularity + weight * boost``, where ``boost`` is
the natural log of the movie's share of all 7+ ratings given by women (add-one
smoothed). Scores come from a static file built once from aggregate rating counts;
nothing is retrained or recomputed while serving.

Build the file from the per-movie counts export (columns movie_id, f_rated, f_good,
m_rated, m_good)::

    python -m src.experimentation.women_boost build --counts women_lift_counts.csv

Print the experiment's Treatment version for a deployed model version::

    python -m src.experimentation.women_boost version --model-version <MODEL_VERSION>
"""

import argparse
import csv
import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from src.experimentation.cost_reranking import RerankingUnavailable, ScoredCandidate

POLICY = 'women_popularity_boost'
ALGORITHM = 'women-popularity-boost-v1'
DEFAULT_BOOST_PATH = Path(__file__).with_name('data') / 'women_popularity_boost.json'
GOOD_RATING = 7


@dataclass(frozen=True)
class WomenBoostConfig:
    weight: Decimal = Decimal('0.2')
    pool_size: int = 100

    def __post_init__(self):
        weight = self.weight
        if isinstance(weight, bool) or not isinstance(weight, (str, int, Decimal)):
            raise ValueError('boost weight must be a decimal string, integer or Decimal')
        weight = Decimal(str(weight))
        if not weight.is_finite() or weight < 0:
            raise ValueError('boost weight must be finite and nonnegative')
        object.__setattr__(self, 'weight', weight)
        if type(self.pool_size) is not int or not 20 <= self.pool_size <= 200:
            raise ValueError('pool size must be between 20 and 200')


@dataclass(frozen=True)
class BoostScores:
    scores: Mapping[str, float]
    missing_score: float
    sha256: str

    def get(self, movie_id: str) -> float:
        return self.scores.get(movie_id, self.missing_score)


def build_scores(rows: Iterable[Mapping[str, object]]) -> dict:
    """Return the boost file contents from per-movie rating counts by gender."""
    good = {}
    for row in rows:
        movie_id = row['movie_id']
        f_good = int(row['f_good'])
        if not isinstance(movie_id, str) or not movie_id or f_good < 0 or movie_id in good:
            raise ValueError('counts need unique movie IDs and nonnegative f_good')
        good[movie_id] = f_good
    total = sum(good.values())
    if total <= 0:
        raise ValueError('counts contain no 7+ ratings from women')
    return {
        'algorithm': ALGORITHM,
        'description': f"ln((women's {GOOD_RATING}+ ratings of the movie + 1) / women's {GOOD_RATING}+ ratings of all movies)",
        'women_good_ratings': total,
        'missing_score': math.log(1 / total),
        'scores': {movie_id: math.log((count + 1) / total) for movie_id, count in sorted(good.items())},
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@lru_cache(maxsize=4)
def load_scores(path: Path = DEFAULT_BOOST_PATH) -> BoostScores:
    path = Path(path)
    payload = json.loads(path.read_text(encoding='utf-8'))
    if payload.get('algorithm') != ALGORITHM:
        raise ValueError('boost file was built for a different algorithm')
    scores = payload['scores']
    missing = payload['missing_score']
    values = [*scores.values(), missing]
    if not scores or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values):
        raise ValueError('boost scores must be finite numbers')
    return BoostScores({str(k): float(v) for k, v in scores.items()}, float(missing), _sha256(path))


def treatment_version(model_version: str, config: WomenBoostConfig, boost: BoostScores) -> str:
    """Identify the algorithm, configuration, boost file and model pin."""
    manifest = dict(algorithm=ALGORITHM, model_version=model_version,
                    weight=format(config.weight.normalize(), 'f'), pool_size=config.pool_size,
                    boost_sha256=boost.sha256)
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:16]
    return f'{ALGORITHM}-{digest}'


def rerank(candidates: Iterable[ScoredCandidate], boost: BoostScores, *, k: int = 20,
           config: WomenBoostConfig = WomenBoostConfig(),
           exclude_movie_ids: Iterable[str] = ()) -> tuple[str, ...]:
    """Return the top ``k`` movie IDs after adding the weighted boost to each score.

    Only the first ``pool_size`` usable candidates are reranked. Candidates keep
    their order on ties. Excluded, duplicate and non-finite candidates are
    dropped; fewer than ``k`` usable candidates is unavailable.
    """
    if type(k) is not int or not 1 <= k <= 20:
        raise ValueError('k must be between 1 and 20')
    weight = float(config.weight)
    excluded, seen, scored = set(exclude_movie_ids), set(), []
    for index, candidate in enumerate(candidates):
        if len(scored) == config.pool_size:
            break
        if (candidate.movie_id in excluded or candidate.movie_id in seen
                or not math.isfinite(candidate.score)):
            continue
        seen.add(candidate.movie_id)
        scored.append((candidate.score + weight * boost.get(candidate.movie_id), -index, candidate.movie_id))
    if len(scored) < k:
        raise RerankingUnavailable('not enough candidates to rerank')
    scored.sort(reverse=True)
    return tuple(movie_id for _, _, movie_id in scored[:k])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser('build', help='Build the boost file from per-movie counts.')
    build.add_argument('--counts', type=Path, required=True)
    build.add_argument('--output', type=Path, default=DEFAULT_BOOST_PATH)
    version = commands.add_parser('version', help="Print the experiment's Treatment version.")
    version.add_argument('--model-version', required=True)
    version.add_argument('--weight', default='0.2')
    version.add_argument('--pool-size', type=int, default=100)
    version.add_argument('--boost-path', type=Path, default=DEFAULT_BOOST_PATH)
    args = parser.parse_args(argv)
    if args.command == 'build':
        with args.counts.open(newline='', encoding='utf-8') as handle:
            payload = build_scores(csv.DictReader(handle))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=1, sort_keys=True) + '\n', encoding='utf-8')
        print(f"wrote {len(payload['scores'])} movies to {args.output}")
    else:
        config = WomenBoostConfig(Decimal(args.weight), args.pool_size)
        print(treatment_version(args.model_version, config, load_scores(args.boost_path)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
