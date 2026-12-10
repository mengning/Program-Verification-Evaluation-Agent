"""Turn source-only commits into the ProgramBench compile.sh archive contract."""
import json
import subprocess
import tarfile
import uuid

from .catalog import LOCK, has_task, digest
from .docker_io import docker, official_image
from .repository_generation import build_command, discover
from .network import job_egress
from .sandbox import BUILD_SANDBOX, cleanup
from .source import MAX_COMPRESSED, normalize, safe_path

TASK_MANIFEST = 'task/manifest.json'
SUBMISSION = 'submission.tar.gz'
WORKSPACE = '/workspace'


def task_manifest(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('schema_version') != 1:
        raise ValueError('task/manifest.json 需要 schema_version 1。')
    task = data.get('task_id')
    if not isinstance(task, str) or not has_task(task):
        raise ValueError('任务清单中的 task_id 不在 ProgramBench 任务目录中。')
    return data


def source_directory(configured, has_solution):
    if configured == '.':
        return None
    if configured is not None:
        return safe_path(configured).as_posix()
    return 'solution' if has_solution() else None


def stage_source(data, out, *, source_dir=None):
    """Write a clean submission, preferring a checked-in compile.sh."""
    out.mkdir(parents=True, exist_ok=True)
    archive = out / SUBMISSION
    source = out / 'source.tar.gz'
    meta = normalize(data, source, repository_archive=True, require_build_script=False,
                     source_dir=source_dir)
    with tarfile.open(source, 'r:gz') as staged:
        existing = 'compile.sh' in staged.getnames()
    if existing:
        if meta['file_count'] < 2:
            raise ValueError('候选至少需要 compile.sh 和一份源码文件。')
        recipe = {'kind': 'compile-script'}
        source.replace(archive)
    else:
        recipe, _, _ = discover(source)
        command = build_command(recipe, source_root=WORKSPACE)
        script = ('#!/bin/sh\nset -eu\ncd "$(dirname "$0")"\n' + command + '\n').encode()
        packed = normalize(source.read_bytes(), archive, compile_script=script)
        meta['file_count'] = packed['file_count']
        source.unlink()
    return {**meta, 'source_kind': 'repository', 'source_dir': source_dir,
            'build_recipe': recipe['kind'], 'submission_sha256': digest(archive)}


def stage_repository(repository, plan, out, *, reuse_archive=False):
    ref = plan['commit']
    if reuse_archive:
        data = repository.file(SUBMISSION, ref, optional=True, limit=MAX_COMPRESSED)
        if data is not None:
            meta = normalize(data, out / SUBMISSION)
            delivery = repository.file('delivery.json', ref, optional=True, limit=65536)
            if delivery is not None:
                manifest = json.loads(delivery)
                if (not isinstance(manifest, dict) or manifest.get('benchmark_instance') != plan['task']
                        or manifest.get('submission_sha256') != meta['source_sha256']):
                    raise ValueError('已有提交包的任务 ID 或 SHA-256 与交付清单不一致。')
            return {'repository': repository.name, 'commit': ref, **meta, 'source_kind': 'submission',
                    'submission_sha256': digest(out / SUBMISSION)}
    meta = stage_source(repository.source_archive(ref), out, source_dir=plan.get('source_dir'))
    return {'repository': repository.name, 'commit': ref, **meta}


def check_build(image, archive, log, *, egress=None):
    name = 've-pack-' + uuid.uuid4().hex[:14]
    network_args = egress.args() if egress else ['--network', 'none']
    try:
        docker('run', '--rm', '-d', '--name', name, *BUILD_SANDBOX, *network_args, '--read-only',
               '--mount', f'type=volume,dst={WORKSPACE},volume-nocopy',
               '--mount', 'type=volume,dst=/tmp,volume-nocopy',
               '--entrypoint', 'sleep', image, '960')
        docker('exec', '--user', '0:0', name, 'chmod', '1777', WORKSPACE, '/tmp')
        command = ('tar xzf - && chmod +x ./compile.sh && ./compile.sh && '
                   'test -f ./executable && test ! -L ./executable && test -x ./executable && '
                   'sha256sum ./executable')
        with archive.open('rb') as source, log.open('wb') as output:
            result = subprocess.run(['docker', 'exec', '-i', '--user', '65534:65534', '-e', 'HOME=/tmp',
                                     '-w', WORKSPACE, name, 'sh', '-ec', command],
                                    stdin=source, stdout=output, stderr=subprocess.STDOUT, timeout=900)
        return result.returncode
    except subprocess.TimeoutExpired:
        with log.open('ab') as output:
            output.write(b'\nClean build exceeded 900 seconds.\n')
        return 124
    finally:
        if log.is_file() and log.stat().st_size > 512 * 1024:
            with log.open('r+b') as output:
                output.truncate(512 * 1024)
        cleanup('rm', '-f', '-v', name)


def validate_submission(task, source, data_dir, out, *, candidate_image=None):
    image, digests = official_image(task, data_dir, candidate_image=candidate_image)
    with job_egress(docker) as egress:
        network = egress.network if egress else 'none'
        code = check_build(image, out / SUBMISSION, out / 'build.log', egress=egress)
    summary = {'kind': 'programbench_submission', 'status': 'packed' if code == 0 else 'build_failed',
               'schema_version': 1, 'benchmark_instance': task, 'source': source,
               'candidate_commit': source['commit'], 'submission_sha256': source['submission_sha256'],
               'build': {'exit_code': code, 'image_id': image, 'repo_digests': digests,
                         'network': network, 'scratch': 'disposable Docker volumes'},
               'programbench_version': LOCK['programbench_version'], 'test_revision': LOCK['test_revision']}
    (out / 'report.md').write_text(
        f"# ProgramBench 提交打包\n\n任务 {task}。候选提交 {source['commit']}。\n\n"
        f"重建退出码 {code}，Docker 网络 `{network}`，包的 SHA-256 为 {source['submission_sha256']}。\n")
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    return summary
