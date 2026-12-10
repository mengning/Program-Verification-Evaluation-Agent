"""Run only controller-constructed Docker operations."""
from contextlib import contextmanager
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import subprocess
import uuid
import warnings

from .catalog import LOCK, ROOT, lookup


def docker(*args, timeout=90, **kwargs):
    return subprocess.run(['docker', *map(str, args)], capture_output=True, timeout=timeout, check=True, **kwargs).stdout.strip()


def cleanup(*args):
    try:
        subprocess.run(['docker', *args], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        warnings.warn(f'Docker cleanup could not finish for {args[-1]}: {error}', RuntimeWarning, stacklevel=2)


def image_info(reference):
    try:
        return json.loads(docker('image', 'inspect', reference))[0]
    except subprocess.CalledProcessError:
        raise ValueError(f'Missing local image {reference}. Prepare it on the Docker host.') from None


def evaluation_label(out):
    identity = hashlib.sha256(str(Path(out).resolve()).encode()).hexdigest()[:24]
    return 'verification.run=' + identity


def official_ref(task, data_dir, *, candidate_image=None):
    name = lookup(task)[0]['image']
    catalog = json.loads((ROOT / 'manifests/task-images.json').read_text())
    if any(catalog[key] != LOCK[key] for key in ('programbench_version', 'test_revision')):
        raise ValueError('Bundled image pins do not match the benchmark release.')
    bundled = catalog['tasks'].get(task, {}).get('image')
    file = Path(data_dir) / 'image-pins.json'
    configured = None
    if file.is_file():
        pins = json.loads(file.read_text())
        if not isinstance(pins, dict):
            raise ValueError('image-pins.json must contain an object keyed by task ID.')
        configured = pins.get(task)
    refs = [ref for ref in (candidate_image, configured, bundled) if ref is not None]
    if any(not isinstance(ref, str) or not re.fullmatch(re.escape(name) + '@sha256:[0-9a-f]{64}', ref) for ref in refs):
        raise ValueError('An official image pin must be a digest in its published registry repository.')
    if len(set(refs)) > 1:
        raise ValueError('候选构建镜像摘要与 Evaluate 的任务镜像配置不一致。')
    if refs:
        return refs[0]
    return f"{name}:{LOCK['task_image_tag']}"


def official_image(task, data_dir, *, candidate_image=None):
    name = lookup(task)[0]['image']
    ref = official_ref(task, data_dir, candidate_image=candidate_image)
    info = image_info(ref)
    if info['Architecture'] != 'amd64' or info['Os'] != 'linux':
        raise ValueError('Official task images must be linux/amd64.')
    digests = [d for d in info.get('RepoDigests', []) if d.startswith(name + '@sha256:')]
    if not digests:
        raise ValueError('Official image has no matching repository digest.')
    # Run by immutable local ID. Record registry digests for cross-host replay.
    return info['Id'], sorted(digests)


def isolated_fixture(data_dir, task):
    path = Path(data_dir) / 'official-network-fixtures.json'
    fixture = json.loads(path.read_text()).get(task) if path.is_file() else None
    if fixture is None:
        return None
    name, dns = fixture['network'], fixture['dns']
    if not re.fullmatch(r've-fixtures-[a-z0-9-]+', name) or not IPv4Address(dns).is_private:
        raise ValueError('Invalid official network fixture.')
    [network] = json.loads(docker('network', 'inspect', name))
    members = network.get('Containers') or {}
    label = (network.get('Labels') or {}).get('verification.fixture')
    if (not network.get('Internal') or network.get('Driver') != 'bridge'
            or not label
            or not any(info['IPv4Address'].partition('/')[0] == dns for info in members.values())):
        raise ValueError('Official fixtures must use an internal Docker network with an attached DNS service.')
    verified = {'network': name, 'dns': dns}
    if 'pytest_workers' in fixture:
        workers = fixture['pytest_workers']
        if type(workers) is not int or not 1 <= workers <= 8:
            raise ValueError('Invalid official fixture pytest worker count.')
        verified['pytest_workers'] = workers
    for suffix in ('ca', 'resolver'):
        field = f'{suffix}_volume'
        if not (configured := fixture.get(field)):
            continue
        if not re.fullmatch(rf've-fixtures-[a-z0-9-]+-{suffix}', configured):
            raise ValueError(f'Invalid official fixture {suffix} volume.')
        [volume] = json.loads(docker('volume', 'inspect', configured))
        if volume.get('Driver') != 'local' or (volume.get('Labels') or {}).get('verification.fixture') != label:
            raise ValueError(f'Official fixture {suffix} volume must be labeled for the same internal network.')
        verified[field] = configured
        if suffix == 'resolver':
            mount = volume.get('Mountpoint', '')
            if not Path(mount).is_absolute() or any(char in mount for char in ',\r\n'):
                raise ValueError('Invalid Docker resolver volume mountpoint.')
            verified['resolver_file'] = str(Path(mount) / 'resolv.conf')
    return verified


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
            cleanup('rm', '-f', helper)
        cleanup('volume', 'rm', volume)
