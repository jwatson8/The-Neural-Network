"""Read-only, bounded exposure audit. Outputs aggregates, never user-level records.

This file is self-contained apart from the existing database connector so it
can also be copied into an older API container for the pre-deployment audit.
"""
import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re

import joblib
import numpy as np
from sqlalchemy import inspect, text

AUDIT_VERSION = 'feedback_exposure_v1'
CHECKPOINTS = (100, 500, 1000, 5000, 10000, 20000)


def timestamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Audit timestamps require a timezone')
    return result.astimezone(UTC)


def reference(model_path):
    with Path(model_path).open('rb') as stream:
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        stream.seek(0)
        model = joblib.load(stream)  # Trusted local deployment artifact only.
    ids = [str(movie['movie_id']) for movie in model['movies']]
    popularity = np.asarray(model['popularity'], dtype=float)
    order = sorted(range(len(ids)), key=lambda i: (-popularity[i], ids[i]))
    size = max(1, math.ceil(.2 * len(ids)))
    return dict(model_sha256=sha, catalog_ids=sorted(ids), head_ids=[ids[i] for i in order[:size]],
                head_definition='Top ceil(20% of catalog) by bundle popularity, ties by movie ID',
                model_version=model.get('update_metadata', {}).get('version', 'legacy'))


def distribution(counts, ref):
    total = sum(counts.values())
    catalog, head = set(ref['catalog_ids']), set(ref['head_ids'])
    in_catalog = sum(counts.get(i, 0) for i in catalog)
    head_count = sum(counts.get(i, 0) for i in head)
    hhi = sum((count / total) ** 2 for count in counts.values()) if total else None
    return dict(exposures=total, unique_titles=len(counts),
        catalog_coverage=len(set(counts) & catalog) / len(catalog) if catalog else None,
        hhi=hhi, effective_titles=1 / hhi if hhi else None,
        top20_share=sum(sorted(counts.values(), reverse=True)[:20]) / total if total else None,
        reference_head_share=head_count / in_catalog if in_catalog else None,
        reference_tail_share=(in_catalog - head_count) / in_catalog if in_catalog else None,
        out_of_reference_exposures=total - in_catalog)


def group_metrics(rows, ref, prices):
    actual, shadow, selected = Counter(), Counter(), Counter()
    users, latencies, reasons, brackets = set(), [], Counter(), Counter()
    applied, baseline_valid, price_sum, priced, over600 = 0, True, 0., 0, 0
    for row in rows:
        ids = [str(item['movie_id']) for item in row['recommendations']]
        actual.update(ids)
        meta = row.get('feedback_metadata') or {}
        baseline = list(ids)
        if meta.get('applied'):
            applied += 1
            valid = (len(ids) == 20 and ids[-1] == meta.get('selected_movie_id')
                     and isinstance(meta.get('original_last_movie_id'), str))
            if valid:
                baseline[-1] = meta['original_last_movie_id']
                selected.update([ids[-1]])
            else:
                baseline_valid = False
        shadow.update(baseline)
        users.add(row['user_id'])
        latency = float(row['serve_duration_ms'])
        latencies.append(latency)
        over600 += latency >= 600
        reasons.update([meta.get('reason', 'legacy_no_feedback_metadata')])
        brackets.update([meta.get('age_bracket', 'not_snapshotted')])
        for identifier in ids:
            price = prices.get(identifier)
            if price is not None:
                price_sum += price
                priced += 1
    return dict(requests=len(rows), unique_users=len(users), applied_requests=applied,
        applied_fraction=applied / len(rows) if rows else None,
        actual=distribution(actual, ref),
        paired_unmodified_ranking=distribution(shadow, ref) if baseline_valid else None,
        paired_reconstruction_valid=baseline_valid, unique_exploration_titles=len(selected),
        p50_ms=float(np.quantile(latencies, .5)) if latencies else None,
        p95_ms=float(np.quantile(latencies, .95)) if latencies else None,
        requests_at_least_600ms=over600,
        mean_known_recommended_license_price=price_sum / priced if priced else None,
        priced_exposures=priced, reasons=dict(reasons), age_brackets=dict(brackets),
        top_titles=[{'movie_id': i, 'exposures': n} for i, n in actual.most_common(20)])


def analyze(rows, ref, prices):
    groups = defaultdict(list)
    for row in rows:
        meta = row.get('feedback_metadata') or {}
        groups['all'].append(row)
        groups['route:' + row['model_route']].append(row)
        # Before rollout, lack of a recorded assignment is only a proxy: a failed
        # assigned Treatment could also lack an exposure FK. Report that limit.
        eligible = (row['model_route'] == 'popularity_fallback'
                    and row.get('experiment_assignment_id') is None
                    and meta.get('reason') != 'assigned_experiment')
        if eligible:
            groups['popularity_nonexperiment'].append(row)
    result = {name: group_metrics(values, ref, prices) for name, values in groups.items()}
    for name in ('all', 'popularity_nonexperiment'):
        values = groups.get(name, [])
        if name not in result:
            result[name] = group_metrics([], ref, prices)
        result[name]['equal_request_checkpoints'] = {
            str(n): group_metrics(values[:n], ref, prices)
            for n in CHECKPOINTS if len(values) >= n}
    return result


def run(engine, start, end, ref, *, max_serves=20000, label='audit'):
    if start >= end or not 100 <= max_serves <= 100000:
        raise ValueError('Use an increasing window and 100..100000 sampled serves')
    with engine.begin() as connection:
        connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        connection.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
        columns = {c['name'] for c in inspect(connection).get_columns('recommendation_serves')}
        metadata = 's.feedback_metadata' if 'feedback_metadata' in columns else 'NULL'
        params = dict(start=start, end=end, maximum=max_serves)
        totals = [dict(r) for r in connection.execute(text('''
            SELECT model_route, model_version, count(*) AS requests,
                   min(served_at) AS first_request, max(served_at) AS last_request
            FROM recommendation_serves WHERE served_at >= :start AND served_at < :end
            GROUP BY model_route, model_version ORDER BY requests DESC
        '''), params).mappings()]
        rows = [dict(r) for r in connection.execute(text(f'''
            SELECT s.request_id, s.user_id, s.served_at, s.model_route, s.model_version,
                   s.recommendations, s.serve_duration_ms, s.experiment_assignment_id,
                   {metadata} AS feedback_metadata
            FROM recommendation_serves s
            WHERE s.served_at >= :start AND s.served_at < :end
            ORDER BY md5('m4-feedback-v1:' || s.request_id::text), s.request_id
            LIMIT :maximum
        '''), params).mappings()]
        prices = {i: float(p) if p is not None and math.isfinite(float(p)) and p >= 0 else None for i, p in connection.execute(
            text('SELECT movie_id, license_cost FROM movies'))}
        charges = [dict(r) for r in connection.execute(text('''
            SELECT movie_id, count(*) AS charges, sum(license_cost) AS known_cost,
                   count(license_cost) AS priced_charges
            FROM licensing_costs WHERE charged_at >= :start AND charged_at < :end
            GROUP BY movie_id
        '''), params).mappings()]
        latest = dict(connection.execute(text('''
            SELECT (SELECT max(event_time) FROM stream_events) AS latest_retained_event,
                   (SELECT max(charged_at) FROM licensing_costs) AS latest_charge
        ''')).mappings().one())
    count = sum(row['requests'] for row in totals)
    groups = analyze(rows, ref, prices)
    play_counts = Counter({row['movie_id']: row['charges'] for row in charges})
    pop = groups['popularity_nonexperiment']
    warnings = []
    if not rows:
        warnings.append('No recommendation serves in this window')
    if pop['requests'] >= 100 and pop['actual']['top20_share'] >= .5:
        warnings.append('Popularity exposure concentration: top 20 titles receive at least 50% of slots')
    if pop['reasons'].get('policy_error', 0):
        warnings.append('Exploration policy errors occurred; inspect deployment logs')
    if pop['requests_at_least_600ms']:
        warnings.append('Some sampled popularity requests reached 600ms')
    return dict(audit_version=AUDIT_VERSION, label=label, generated_at=datetime.now(UTC).isoformat(),
        window={'start': start.isoformat(), 'end_exclusive': end.isoformat()}, reference=ref,
        sampling=dict(method='Lowest MD5(m4-feedback-v1:request UUID), same deterministic seed namespace per window',
            available_requests=count, sampled_requests=len(rows), cap=max_serves,
            sample_fingerprint=hashlib.sha256('|'.join(str(r['request_id']) for r in rows).encode()).hexdigest()),
        source_routes=totals, groups=groups, freshness=latest,
        observed_charges=dict(distribution=distribution(play_counts, ref),
            priced=sum(r['priced_charges'] for r in charges),
            known_cost=float(sum(r['known_cost'] or 0 for r in charges)),
            definition='Ledger entries: first recorded watch or a watch after a 24-hour gap; not every play or causal conversions'),
        monitoring_warnings=warnings,
        evidence_limits=[
            'Served lists are exposure proxies; no proof of viewing, relevance, or counterfactual user utility.',
            'Concentration and exposure/charge alignment are risk signals, not causal proof of a reinforcing loop.',
            'A low live SVD share does not remove popularity ranking and retraining feedback paths.',
            'Paired unmodified ranking reconstructs only mechanical exposure changes, not unobserved engagement.',
            'Compare equal_request_checkpoints; raw unique-title coverage depends on sample size.',
            'Pre-rollout nonexperiment status is a recorded-assignment proxy; post-rollout exclusion has explicit provenance.',
            'Latest timestamps indicate freshness, not ingestion completeness; charge data can lag.',
            'Age brackets before rollout are not snapshotted. Assigned experiments and route/model mix can confound pooled comparisons.'])


def compact(report):
    return dict(window=report['window'], sampling=report['sampling'], source_routes=report['source_routes'],
        popularity={k: v for k, v in report['groups']['popularity_nonexperiment'].items()
                    if k not in ('equal_request_checkpoints', 'top_titles')},
        observed_charges=report['observed_charges'], freshness=report['freshness'],
        monitoring_warnings=report['monitoring_warnings'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', type=timestamp)
    parser.add_argument('--end', type=timestamp, default=datetime.now(UTC))
    parser.add_argument('--hours', type=float, default=24)
    parser.add_argument('--max-serves', type=int, default=20000)
    parser.add_argument('--label', default='audit')
    parser.add_argument('--reference', type=Path, help='Reuse reference from an earlier aggregate audit JSON')
    parser.add_argument('--model-sha', help='Freeze an immutable registered artifact instead of the current alias')
    parser.add_argument('--summary', type=Path, help='Print the compact summary of an existing aggregate audit')
    args = parser.parse_args()
    if args.summary:
        print(json.dumps(compact(json.loads(args.summary.read_text())), indent=2, default=str))
        return
    start = args.start or args.end - timedelta(hours=args.hours)
    if args.reference:
        ref = json.loads(args.reference.read_text())['reference']
    else:
        path = Path(os.getenv('MODEL_PATH', '/inputs/model.joblib'))
        if args.model_sha:
            if not re.fullmatch('[a-f0-9]{64}', args.model_sha):
                parser.error('Expected a SHA256 digest')
            registered = path.parent / 'models' / (args.model_sha + '.joblib')
            if registered.is_file():
                path = registered
            elif hashlib.sha256(path.read_bytes()).hexdigest() != args.model_sha:
                parser.error('Baseline artifact is not available')
        ref = reference(path)
    from src.database.database import get_engine
    report = run(get_engine(), start, args.end, ref, max_serves=args.max_serves, label=args.label)
    print(json.dumps(report, indent=2, default=str, allow_nan=False))


if __name__ == '__main__':
    main()
