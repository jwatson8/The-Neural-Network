"""A replay verifies frozen data and champion before any archive or retraining."""
from datetime import date
import gzip
import hashlib
import json

import pytest

from src.model_updates.daily import digest, load_replay


@pytest.mark.parametrize('problem', ['champion', 'snapshot', 'pending', 'promoted', 'eligible'])
def test_replay_refuses_changed_inputs_and_non_rejections(tmp_path, problem):
    day = date(2026, 1, 3)
    directory = tmp_path / 'daily' / day.isoformat()
    directory.mkdir(parents=True)
    (tmp_path / 'model.joblib').write_bytes(b'trusted champion bytes')
    payload = json.dumps({'events': [], 'captured_at': '2026-01-04T08:00:00Z'}).encode()
    with gzip.open(directory / 'snapshot.json.gz', 'wb') as stream:
        stream.write(payload)
    report = dict(status='retain_champion', champion_sha256=digest(tmp_path / 'model.joblib'),
                  snapshot_sha256=hashlib.sha256(payload).hexdigest(), attempt_id='original-attempt')
    (directory / 'report.json').write_text(json.dumps(report))
    snapshot, provenance = load_replay(tmp_path, day)
    assert snapshot['events'] == [] and provenance['attempt_id'] == 'original-attempt'
    if problem == 'champion':
        (tmp_path / 'model.joblib').write_bytes(b'other champion')
    elif problem == 'snapshot':
        with gzip.open(directory / 'snapshot.json.gz', 'wb') as stream:
            stream.write(b'{"events": ["modified"]}')
    elif problem == 'pending':
        (tmp_path / 'promotion-pending.json').write_text('{}')
    elif problem == 'promoted':
        (directory / 'promotion.json').write_text('{}')
    else:
        report['status'] = 'awaiting_approval'
        (directory / 'report.json').write_text(json.dumps(report))
    with pytest.raises(ValueError):
        load_replay(tmp_path, day)


def test_repeated_replay_preserves_original_capture_provenance(tmp_path):
    day = date(2026, 1, 3)
    directory = tmp_path / 'daily' / day.isoformat()
    directory.mkdir(parents=True)
    (tmp_path / 'model.joblib').write_bytes(b'champion')
    payload = b'{"events": []}'
    with gzip.open(directory / 'snapshot.json.gz', 'wb') as stream:
        stream.write(payload)
    original = dict(attempt_id='original', git_commit_sha='capture-commit')
    report = dict(status='retain_champion', champion_sha256=digest(tmp_path / 'model.joblib'),
                  snapshot_sha256=hashlib.sha256(payload).hexdigest(), attempt_id='first-replay',
                  git_commit_sha='replay-commit', replayed_from=original)
    (directory / 'report.json').write_text(json.dumps(report))
    _, provenance = load_replay(tmp_path, day)
    assert provenance['attempt_id'] == 'first-replay'
    assert provenance['prior_replay'] == original
