"""One fixed promotion policy shared by training and automatic deployment."""
import math

POLICY = 'ndcg20-coverage-v3'


def coverage_tie_break(comparison):
    """No accuracy-loss allowance: coverage requires a nonnegative ranking bound.

    Require a positive paired 95% lower bound on SVD coverage gain, at least 100
    coverage users, and nonzero ranking quality. More training rows or catalog
    diversity alone cannot authorize promotion.
    """
    measured = comparison.get('coverage', {})
    old, new = measured.get('champion_svd_fraction'), measured.get('candidate_svd_fraction')
    gain = measured.get('svd_gain_lower_95')
    all_users = comparison.get('groups', {}).get('all', {})
    quality = [all_users.get(name, {}).get('ndcg_at_20') for name in ('champion', 'candidate')]
    return (measured.get('users', 0) >= 100
            and measured.get('users') == measured.get('population_users')
            and all(isinstance(value, (int, float)) and math.isfinite(value) for value in (old, new, gain))
            and 0 <= old < new <= 1 and gain > 0
            and all(isinstance(value, (int, float)) and math.isfinite(value) and 0 < value <= 1
                    for value in quality))


def rejection_reasons(comparison, drift, min_users=100):
    reasons = []
    if comparison.get('groups', {}).get('all', {}).get('users', 0) < max(100, min_users):
        reasons.append('Insufficient held-out users with eligible positive ratings')
    lower = comparison.get('paired_delta_lower_95')
    if (lower is None or not math.isfinite(lower) or lower < 0
            or (lower == 0 and not coverage_tie_break(comparison))):
        reasons.append('Need a positive NDCG improvement lower bound, or a nonnegative bound plus a proven SVD coverage gain')
    latency = comparison.get('candidate_p95_ms')
    if latency is None or not math.isfinite(latency) or latency >= 600 or latency < 0:
        reasons.append('Candidate inference check exceeds 600ms or has no valid samples')
    if any(drift.get(k, {}).get('status') != 'no_drift' for k in ('events', 'ratings')):
        reasons.append('Drift detected or insufficient drift evidence; investigate before promotion')
    return reasons
