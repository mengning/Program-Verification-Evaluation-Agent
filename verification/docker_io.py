"""Run only controller-constructed Docker operations."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

from .catalog import LOCK, ROOT, lookup


def docker(*args, timeout=90, **kwargs):
    return subprocess.run(['docker', *map(str, args)], capture_output=True, timeout=timeout, check=True, **kwargs).stdout.strip()


def image_info(reference):
    try:
        return json.loads(docker('image', 'inspect', reference))[0]
    except subprocess.CalledProcessError:
        raise ValueError(f'Missing local image {reference}. Prepare it on the Docker host.') from None


def evaluation_label(out):
    identity = hashlib.sha256(str(Path(out).resolve()).encode()).hexdigest()[:24]
    return 'verification.run=' + identity


def official_ref(task, data_dir):
    name = lookup(task)[0]['image']
    file = Path(data_dir) / 'image-pins.json'
    if file.is_file():
        pins = json.loads(file.read_text())
        if not isinstance(pins, dict):
            raise ValueError('image-pins.json must contain an object keyed by task ID.')
        if (configured := pins.get(task)) is not None:
            if not isinstance(configured, str) or not re.fullmatch(re.escape(name) + '@sha256:[0-9a-f]{64}', configured):
                raise ValueError('An official image pin must be a digest in its published registry repository.')
            return configured
    return f"{name}:{LOCK['task_image_tag']}"


def official_image(task, data_dir):
    name = lookup(task)[0]['image']
    ref = official_ref(task, data_dir)
    info = image_info(ref)
    if info['Architecture'] != 'amd64' or info['Os'] != 'linux':
        raise ValueError('Official task images must be linux/amd64.')
    digests = [d for d in info.get('RepoDigests', []) if d.startswith(name + '@sha256:')]
    if not digests:
        raise ValueError('Official image has no matching repository digest.')
    # Run by immutable local ID. Record registry digests for cross-host replay.
    return info['Id'], sorted(digests)


@contextmanager
def wheel_volume(data_dir):
    folder = Path(data_dir) / 'wheels'
    lock = ROOT / 'requirements-eval.lock.txt'
    from .catalog import digest

    prepared = folder / digest(lock)
    if prepared.is_dir():
        folder = prepared
    if not folder.is_dir() or not any(folder.iterdir()):
        yield None
        return
    expected = set(re.findall(r'sha256:([0-9a-f]{64})', lock.read_text()))
    wheels = sorted(p for p in folder.iterdir() if p.is_file())
    if {digest(p) for p in wheels} != expected:
        raise ValueError(f'Offline dependencies do not match {lock.name}.')
    volume = 've-wheels-' + uuid.uuid4().hex[:16]
    helper = None
    docker('volume', 'create', volume)
    try:
        # Only the checksum-verified release artifacts are staged in the named volume.
        helper = docker('create', '--pull', 'never', '--network', 'none', '--mount',
                        f'type=volume,src={volume},dst=/wheels', os.getenv('VE_REPO_IMAGE', 'python:3.12-slim'), 'sleep', '600').decode()
        docker('start', helper)
        for wheel in wheels:
            docker('cp', wheel, helper + ':/wheels/')
        yield volume
    finally:
        if helper:
            docker('rm', '-f', helper)
        docker('volume', 'rm', volume)
