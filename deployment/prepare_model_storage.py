"""Prepare only the model registry directory for the host's non-root writer."""
import argparse
import os
from pathlib import Path
import tempfile


def registry_directory(root):
    root = Path(root).absolute()
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError('Artifact root must be a real directory')
    directory = root / 'models'
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError('Model registry must be a real directory')
    return directory


def prepare(root, owner_uid):
    """Root setup: preserve file contents and use the artifact root's shared group."""
    if owner_uid < 0:
        raise ValueError('Invalid writer UID')
    directory = registry_directory(root)
    directory.mkdir(exist_ok=True)
    # Operate on the directory itself, never recursively or through a symlink.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, owner_uid, directory.parent.stat().st_gid)
        os.fchmod(fd, 0o2775)
    finally:
        os.close(fd)


def check(root):
    """Run as the actual updater user; fail before expensive training if unwritable."""
    directory = registry_directory(root)
    with tempfile.TemporaryDirectory(prefix='.writer-check-', dir=directory) as probe:
        first = Path(probe) / 'first'
        second = Path(probe) / 'second'
        first.write_bytes(b'model-storage-check')
        first.replace(second)
        if second.read_bytes() != b'model-storage-check':
            raise ValueError('Model storage write verification failed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--owner-uid', type=int)
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.check:
        check('/artifacts')
        print('Model storage writable by updater')
    else:
        prepare('/artifacts', args.owner_uid)
        print('Prepared model registry directory for deployment writer')


if __name__ == '__main__':
    main()
