"""Registry setup changes one directory, preserving artifact bytes and identity."""
import os
from pathlib import Path

import pytest

from deployment.prepare_model_storage import check, prepare, registry_directory


@pytest.mark.skipif(os.name != 'posix', reason='POSIX ownership and directory descriptors')
def test_prepare_preserves_artifacts_and_enables_actual_writer(tmp_path):
    models = tmp_path / 'models'
    models.mkdir(mode=0o700)
    artifact = models / 'existing.joblib'
    artifact.write_bytes(b'immutable model')
    before = artifact.stat()
    prepare(tmp_path, os.getuid())
    assert models.stat().st_uid == os.getuid()
    assert models.stat().st_gid == tmp_path.stat().st_gid
    assert models.stat().st_mode & 0o7777 == 0o2775
    assert artifact.read_bytes() == b'immutable model'
    assert artifact.stat().st_ino == before.st_ino
    assert artifact.stat().st_mode == before.st_mode
    check(tmp_path)
    assert list(models.iterdir()) == [artifact]


def test_registry_refuses_regular_file_or_invalid_uid(tmp_path):
    (tmp_path / 'models').write_text('not a directory')
    with pytest.raises(ValueError, match='real directory'):
        registry_directory(tmp_path)
    with pytest.raises(ValueError, match='UID'):
        prepare(tmp_path, -1)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX symlinks')
def test_registry_refuses_symlink_outside_artifacts(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    root = tmp_path / 'artifacts'
    root.mkdir()
    (root / 'models').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='real directory'):
        prepare(root, os.getuid())
    assert list(outside.iterdir()) == []
