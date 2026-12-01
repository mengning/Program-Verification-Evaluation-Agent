"""Offline disposable containers for generated cases and user repository builds."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import uuid
import warnings

from .docker_io import docker
from .resources import ensure_image

PROBE_SCRIPT = Path(__file__).with_name('probe_worker.py').read_text()
SANDBOX = ('--pull', 'never', '--network', 'none', '--init', '--cpus', '2', '--memory', '2g',
           '--memory-swap', '2g', '--pids-limit', '128', '--cap-drop', 'ALL',
           '--security-opt', 'no-new-privileges')
# No host mounts and no inherited environment variables are passed to job containers.


@dataclass(frozen=True)
class VolumeBuild:
    image: str
    volume: str


def image_args(image):
    if isinstance(image, VolumeBuild):
        return ('--mount', f'type=volume,src={image.volume},dst=/ve-source,readonly', image.image)
    return (image,)


def cleanup(*args):
    try:
        subprocess.run(['docker', *args], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        warnings.warn(f'Docker cleanup could not finish for {args[-1]}: {error}', RuntimeWarning, stacklevel=2)


def probe_many(image, executable, cases, *, coverage=False, branches=False, find_effects=False):
    batch_size = 8 if any({'steps'} & case.keys() for case in cases) else 20
    if any(step.get('timeout_seconds', 5) > 5 for case in cases for step in case.get('steps', [case])):
        batch_size = min(batch_size, 4)
    if coverage and (profile_batch := os.getenv('VE_PROFILE_BATCH_SIZE')):
        maximum = int(profile_batch)
        if not 1 <= maximum <= 20:
            raise ValueError('A profiled batch must contain between 1 and 20 cases.')
        batch_size = min(batch_size, maximum)

    def run_batch(selected):
        name = 've-probe-' + uuid.uuid4().hex[:14]
        try:
            job = {'cases': selected, 'coverage': coverage, 'branches': branches, 'find_effects': find_effects}
            size = '192m' if any('go.mod' in case.get('files', {}) for case in job['cases']) else '64m'
            raw = docker('run', '--rm', '-i', '--name', name, *SANDBOX, '--read-only',
                         '--tmpfs', f'/tmp:rw,exec,nosuid,nodev,size={size},mode=1777', '--user', '65534:65534',
                         '--workdir', '/tmp', '--entrypoint', 'python3', *image_args(image), '-c', PROBE_SCRIPT, executable,
                         input=json.dumps(job, ensure_ascii=False).encode(), timeout=150)
            rows = json.loads(raw)
            if len(rows) != len(job['cases']):
                raise ValueError('Repository probe batch did not finish.')
            return rows
        finally:
            cleanup('rm', '-f', name)

    def retry_batch(selected):
        try:
            return run_batch(selected)
        except subprocess.TimeoutExpired:
            if len(selected) == 1:
                return [{'observed': {'error': 'probe_container_timeout'}}]
            mid = len(selected) // 2
            return retry_batch(selected[:mid]) + retry_batch(selected[mid:])

    batches = [cases[offset:offset + batch_size] for offset in range(0, len(cases), batch_size)]
    if len(batches) <= 1:
        return retry_batch(batches[0]) if batches else []
    # Each child container has its own fixtures and counters. Keep results in input order.
    with ThreadPoolExecutor(max_workers=2) as workers:
        return [row for batch in workers.map(retry_batch, batches) for row in batch]


def repo_image():
    ref = os.getenv('VE_REPO_IMAGE', 'python:3.12-slim')
    return ensure_image(ref)['Id']


@contextmanager
def build_candidate(image, archive, out, *, build_script=None, log_name='build.log'):
    name = 've-build-' + uuid.uuid4().hex[:14]
    mount = f'type=volume,src={name},dst=/ve-source'
    try:
        docker('volume', 'create', name)
        docker('run', '--rm', '-d', '--name', name, *SANDBOX, '--mount', mount,
               '--entrypoint', 'sleep', image, '3600')
        docker('exec', '--user', '0:0', name, 'sh', '-ec', 'chmod 1777 /ve-source')
        script = build_script or 'chmod u+x compile.sh && ./compile.sh'
        command = ('tar xzf - && ' + script + ' && '
                   'test -f executable && test ! -L executable && test -x executable')
        with Path(archive).open('rb') as source, (Path(out) / log_name).open('wb') as log:
            result = subprocess.run(['docker', 'exec', '-i', '--user', '65534:65534', '-e', 'HOME=/tmp',
                                     '-w', '/ve-source', name, 'sh', '-ec', command],
                                    stdin=source, stdout=log, stderr=subprocess.STDOUT,
                                    timeout=int(os.getenv('VE_BUILD_TIMEOUT', '660')))
        if result.returncode:
            raise ValueError(f'Build failed. See {log_name}.')
        yield VolumeBuild(image, name), '/ve-source/executable'
    finally:
        cleanup('rm', '-f', name)
        cleanup('volume', 'rm', name)
