"""Compare aggregate audits at an equal request budget and with paired shadow lists."""
import argparse
import json
from pathlib import Path


def compare(before, after):
    a, b = before['reference'], after['reference']
    if any(a[k] != b[k] for k in ('model_sha256', 'catalog_ids', 'head_ids')):
        raise ValueError('Reuse the baseline reference; these audits have different head/catalog definitions')
    if before['window']['end_exclusive'] > after['window']['start']:
        raise ValueError('Before and after windows overlap')
    old = before['groups']['popularity_nonexperiment']
    new = after['groups']['popularity_nonexperiment']
    shared = set(old['equal_request_checkpoints']) & set(new['equal_request_checkpoints'])
    n = max(map(int, shared)) if shared else None
    fields = ('hhi', 'effective_titles', 'top20_share', 'reference_tail_share', 'catalog_coverage', 'unique_titles')
    def delta(left, right):
        return {key: dict(before=left.get(key), after=right.get(key),
                         change=right[key] - left[key] if left.get(key) is not None and right.get(key) is not None else None)
                for key in fields}
    result = dict(before_window=before['window'], after_window=after['window'],
        baseline_reference_sha256=a['model_sha256'], matched_request_budget=n,
        matched_before_after=(delta(old['equal_request_checkpoints'][str(n)]['actual'],
                                    new['equal_request_checkpoints'][str(n)]['actual']) if n else None),
        paired_after_shadow_vs_actual=(delta(new['paired_unmodified_ranking'], new['actual'])
                                       if new['paired_unmodified_ranking'] is not None else None),
        after_applied_requests=new['applied_requests'], after_popularity_requests=new['requests'],
        before_p95_ms=old['p95_ms'], after_p95_ms=new['p95_ms'],
        before_license_price_proxy=old['mean_known_recommended_license_price'],
        after_license_price_proxy=new['mean_known_recommended_license_price'],
        before_source_routes=before['source_routes'], after_source_routes=after['source_routes'],
        before_charges=before['observed_charges'], after_charges=after['observed_charges'],
        limitations=after['evidence_limits'])
    if n is None:
        result['comparison_limit'] = 'Fewer than 100 comparable sampled popularity requests; no equal-budget comparison'
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(json.loads(args.before.read_text()), json.loads(args.after.read_text())), indent=2))


if __name__ == '__main__':
    main()
