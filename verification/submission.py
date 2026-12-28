"""Turn source-only commits into the ProgramBench compile.sh archive contract."""
import hashlib
import json
from pathlib import PurePosixPath
import re
import shlex
import subprocess
import tarfile
import uuid

from . import delivery, elf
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


def stage_source(data, out, *, source_dir=None, inputs=None, custom=None):
    """Write a clean submission, preferring a checked-in compile.sh."""
    out.mkdir(parents=True, exist_ok=True)
    archive = out / SUBMISSION
    source = out / 'source.tar.gz'
    meta = normalize(data, source, repository_archive=True, require_build_script=False,
                     source_dir=source_dir, include_only=inputs)
    with tarfile.open(source, 'r:gz') as staged:
        existing = 'compile.sh' in staged.getnames()
        if inputs is not None:
            actual = {item.name: hashlib.sha256(staged.extractfile(item).read()).hexdigest() for item in staged}
            if actual != inputs:
                raise ValueError('候选源码与 AI 识别时的固定提交不一致。')
    if custom and existing:
        raise ValueError('候选构建入口与目录中的 compile.sh 冲突。')
    if existing:
        if meta['file_count'] < 2:
            raise ValueError('候选至少需要 compile.sh 和一份源码文件。')
        recipe = {'kind': 'compile-script'}
        source.replace(archive)
    else:
        if custom:
            recipe, command = custom
        else:
            recipe, _, _ = discover(source)
            command = build_command(recipe, source_root=WORKSPACE)
        script = ('#!/bin/sh\nset -eu\ncd "$(dirname "$0")"\n' + command + '\n').encode()
        packed = normalize(source.read_bytes(), archive, compile_script=script)
        meta['file_count'] = packed['file_count']
        source.unlink()
    return {**meta, 'source_kind': 'repository', 'source_dir': source_dir,
            'build_recipe': recipe['kind'], 'submission_sha256': digest(archive)}


def stage_script(data, script, out):
    # A standalone script is itself the executable. Never run a build from the reference checkout.
    entry = safe_path(script['path']).as_posix()
    if delivery.SECRET.search(entry) or not re.fullmatch('[0-9a-f]{64}', script['sha256']):
        raise ValueError('候选脚本路径或 SHA-256 无效。')
    path = out / SUBMISSION
    command = ('#!/bin/sh\nset -eu\ncd "$(dirname "$0")"\n'
               f'cp {shlex.quote("./" + entry)} ./executable\nchmod 755 ./executable\n'
               f'echo "{script["sha256"]}  ./executable" | sha256sum -c -\n')
    meta = normalize(data, path, repository_archive=True, compile_script=command.encode(),
                     include_only={entry, 'LICENSE', 'LICENSE.txt', 'LICENSE.md', 'COPYING', 'NOTICE'})
    with tarfile.open(path, 'r:gz') as packed:
        if entry not in packed.getnames() or hashlib.sha256(packed.extractfile(entry).read()).hexdigest() != script['sha256']:
            raise ValueError('源码归档中的候选脚本与 PR 固定提交不一致。')
    return {**meta, 'source_kind': 'repository', 'build_recipe': 'standalone-script',
            'script': script, 'submission_sha256': digest(path)}


def custom_build(plan):
    """Build a fixed command from the checked file. No model-provided shell or argv."""
    selected = plan['selection']
    path = safe_path(selected['path'])
    mode, tool = selected['mode'], plan.get('tool')
    if (plan['inputs'].get(path.name) != selected['sha256'] or
            path.parent != PurePosixPath(plan.get('source_dir') or '.')):
        raise ValueError('构建文件与候选目录不一致。')
    if mode == 'project' and path.name in delivery.PROJECT:
        return None
    file = './' + path.name
    if mode == 'compile' and tool and tool == delivery.COMPILERS.get(path.suffix):
        argv = [tool, *(['build'] if tool == 'go' else []), '-o', './executable', file]
        command = shlex.join(argv)
    elif mode == 'interpreted' and tool and tool == delivery.INTERPRETERS.get(path.suffix):
        command = (f"printf '%s\\n' '#!/usr/bin/env {tool}' > ./executable\n"
                   f"cat {shlex.quote(file)} >> ./executable\nchmod 755 ./executable")
    elif mode in ('builder', 'builder-output') and tool in set(delivery.INTERPRETERS.values()):
        command = shlex.join([tool, file] + (['./executable'] if mode == 'builder-output' else []))
    else:
        raise ValueError('无法使用受支持的构建方式。')
    return {'kind': mode}, command + '\ntest -f ./executable && test ! -L ./executable && test -x ./executable'


def stage_repository(repository, plan, out, *, reuse_archive=False):
    meta = _stage_repository(repository, plan, out, reuse_archive=reuse_archive)
    if plan.get('selection'):
        meta['selection'] = plan['selection']
    return meta


def _stage_repository(repository, plan, out, *, reuse_archive):
    ref = plan['commit']
    if plan.get('binary'):
        if plan['action'] != 'evaluate' or not plan.get('pr_base') or plan.get('source_dir') or plan.get('script'):
            raise ValueError('ELF 直接评测需要唯一的 PR 候选程序。')
        meta = elf.stage(repository.source_archive(ref), plan['binary'], out)
        return {'repository': repository.name, 'commit': ref, **meta}
    if plan.get('script'):
        meta = stage_script(repository.source_archive(ref), plan['script'], out)
        return {'repository': repository.name, 'commit': ref, **meta}
    if plan.get('selection'):
        meta = stage_source(repository.source_archive(ref), out, source_dir=plan.get('source_dir'),
                            inputs=plan['inputs'], custom=custom_build(plan))
        return {'repository': repository.name, 'commit': ref, **meta}
    if reuse_archive and not plan.get('upstream_commit') and not plan.get('task_sources'):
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
    # Only allow the larger outer archive when a verified upstream tree is
    # excluded by selecting a separate candidate directory.
    if plan.get('upstream_commit') and plan.get('source_dir'):
        data = repository.source_archive(ref, with_reference=True)
    else:
        data = repository.source_archive(ref)
    meta = stage_source(data, out, source_dir=plan.get('source_dir'))
    return {'repository': repository.name, 'commit': ref, **meta}


def check_build(image, archive, log, *, egress=None, owner=None):
    labels = ['--label', 'verification.owner=' + owner] if owner else []
    name = 've-pack-' + uuid.uuid4().hex[:14]
    network_args = egress.args() if egress else ['--network', 'none']
    try:
        docker('run', '--rm', '-d', '--name', name, *labels, *BUILD_SANDBOX, *network_args, '--read-only',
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


def validate_submission(task, source, data_dir, out, *, candidate_image=None, owner=None, portable=False):
    if portable:
        from .portable_sdk import LinuxJob, Guest
        job = LinuxJob(data_dir, candidate_image, '')
        image, digests, network = job.image, [job.ref], job.network
        with Guest(job.disk, snapshot=False, env=job.env) as guest:
            cmd = ('mkdir /tmp/build && cd /tmp/build && tar xzf - && chmod +x ./compile.sh && ./compile.sh && '
                   'test -f ./executable && test ! -L ./executable && test -x ./executable && sha256sum ./executable')
            result = guest.run(['sh', '-ec', cmd], input=(out / SUBMISSION).read_bytes(), timeout=900, merged=True)
            (out / 'build.log').write_bytes(result.stdout)
            code = result.returncode
    else:
        image, digests = official_image(task, data_dir, candidate_image=candidate_image)
        with job_egress(docker, owner=owner) as egress:
            network = egress.network if egress else 'none'
            code = check_build(image, out / SUBMISSION, out / 'build.log', egress=egress, owner=owner)
    summary = {'kind': 'programbench_submission', 'status': 'packed' if code == 0 else 'build_failed',
               'schema_version': 1, 'benchmark_instance': task, 'source': source,
               'candidate_commit': source['commit'], 'submission_sha256': source['submission_sha256'],
               'build': {'exit_code': code, 'image_id': image, 'repo_digests': digests,
                         'network': network, 'scratch': 'disposable ext4' if portable else 'disposable Docker volumes'},
               'programbench_version': LOCK['programbench_version'], 'test_revision': LOCK['test_revision']}
    (out / 'report.md').write_text(
        f"# ProgramBench 提交打包\n\n任务 {task}。候选提交 {source['commit']}。\n\n"
        f"重建退出码 {code}，执行网络 `{network}`，包的 SHA-256 为 {source['submission_sha256']}。\n")
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    return summary
