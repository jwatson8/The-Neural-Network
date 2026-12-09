"""Women's popularity boost Treatment over the same candidate paths as Control."""

from collections.abc import Callable
from dataclasses import dataclass, field

from src.experimentation.cost_reranking import RerankingUnavailable
from src.experimentation.decisions import ExperimentDecision
from src.experimentation.women_boost import (
    POLICY, BoostScores, WomenBoostConfig, load_scores, rerank, treatment_version,
)
from src.service.age_policy import DEFAULT_CERTIFICATIONS
from src.service.experiment_routing import ServingRequest, ServingResult
from src.service.recommendation_candidates import CandidateSource, LoadedModelCandidates

BOOSTED_ROUTE = 'popularity_fallback'
BOOSTED_GENDER = 'F'
BOOSTED_PREFIX = 'women_boost:'
PASSTHROUGH_PREFIX = 'women_boost_passthrough:'


@dataclass(frozen=True)
class WomenBoostTreatmentServer:
    """Rerank the popularity fallback for women; pass every other route through.

    The Treatment policy is "boost the popularity fallback, leave other routes
    as they are". A woman whose request lands on the LLM or SVD route gets the
    normal list, served as a fulfilled Treatment (route
    ``women_boost_passthrough:<route>``), so both arms record exposures on the
    same terms. ``passthrough`` serves that normal list with the pinned model.
    Without it, other routes are declined (RerankingUnavailable). Requests from
    anyone but a woman are always declined; they are never enrolled anyway.
    """

    candidate_source: CandidateSource
    model_version: str
    config: WomenBoostConfig = WomenBoostConfig()
    boost: BoostScores = field(default_factory=load_scores)
    model_sha256: str | None = None
    passthrough: Callable[[], ServingResult] | None = None

    @classmethod
    def for_model(cls, handle, store, config, boost=None, certifications=None, passthrough=None):
        source = LoadedModelCandidates(handle.bundle, store, certifications or DEFAULT_CERTIFICATIONS)
        return cls(source, handle.version, config, boost or load_scores(), model_sha256=handle.sha256,
                   passthrough=passthrough)

    @property
    def policy_version(self) -> str:
        return treatment_version(self.model_version, self.config, self.boost)

    def __call__(self, request: ServingRequest, decision: ExperimentDecision) -> ServingResult:
        if (not decision.assigned or decision.variant != 'treatment' or decision.policy != POLICY
                or decision.version != self.policy_version or not isinstance(self.model_version, str)
                or self.model_version.strip().lower() in ('', 'unknown')):
            raise RerankingUnavailable('policy/configuration/model pin does not match the assignment')
        if request.gender != BOOSTED_GENDER:
            raise RerankingUnavailable('the boost applies to women only')
        if self.passthrough is not None:
            normal = self.passthrough()
            if normal.model_route != BOOSTED_ROUTE:
                if normal.model_version != self.model_version or normal.model_sha256 != self.model_sha256:
                    raise RerankingUnavailable('pass-through did not serve the pinned model')
                return ServingResult(
                    recommendations=normal.recommendations, model_version=self.model_version,
                    model_route=f'{PASSTHROUGH_PREFIX}{normal.model_route}', policy=POLICY, fulfilled=True,
                    policy_version=self.policy_version, underlying_route=normal.model_route,
                    model_sha256=self.model_sha256,
                )
        pool = self.candidate_source(request, self.config.pool_size)
        if pool.route != BOOSTED_ROUTE:
            raise RerankingUnavailable('the boost applies to the popularity fallback only')
        selected = rerank(pool.candidates, self.boost, k=request.k, config=self.config,
                          exclude_movie_ids=request.exclude_movie_ids)
        return ServingResult(
            recommendations=selected, model_version=self.model_version,
            model_route=f'{BOOSTED_PREFIX}{pool.route}', policy=POLICY, fulfilled=True,
            policy_version=self.policy_version, underlying_route=pool.route,
            model_sha256=self.model_sha256,
        )
