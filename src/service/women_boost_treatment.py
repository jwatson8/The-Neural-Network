"""Women's popularity boost Treatment over the same candidate paths as Control."""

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


@dataclass(frozen=True)
class WomenBoostTreatmentServer:
    """Rerank the popularity fallback for women; decline every other request.

    A declined request (not a woman, or a personalized route) raises
    RerankingUnavailable, so the router serves normal Control output and records
    no Treatment exposure. Men and users with unknown gender are never changed.
    """

    candidate_source: CandidateSource
    model_version: str
    config: WomenBoostConfig = WomenBoostConfig()
    boost: BoostScores = field(default_factory=load_scores)
    model_sha256: str | None = None

    @classmethod
    def for_model(cls, handle, store, config, boost=None, certifications=None):
        source = LoadedModelCandidates(handle.bundle, store, certifications or DEFAULT_CERTIFICATIONS)
        return cls(source, handle.version, config, boost or load_scores(), model_sha256=handle.sha256)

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
        pool = self.candidate_source(request, self.config.pool_size)
        if pool.route != BOOSTED_ROUTE:
            raise RerankingUnavailable('the boost applies to the popularity fallback only')
        selected = rerank(pool.candidates, self.boost, k=request.k, config=self.config,
                          exclude_movie_ids=request.exclude_movie_ids)
        return ServingResult(
            recommendations=selected, model_version=self.model_version,
            model_route=f'women_boost:{pool.route}', policy=POLICY, fulfilled=True,
            policy_version=self.policy_version, underlying_route=pool.route,
            model_sha256=self.model_sha256,
        )
