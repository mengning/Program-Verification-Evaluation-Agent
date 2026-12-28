"""Run the published ProgramBench evaluator and retain its raw evidence."""
from collections import Counter
from contextlib import ExitStack
import gzip
import json
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from . import elf
from .catalog import ROOT, LOCK, digest, lookup, metadata_path, test_blobs
from .docker_io import docker, evaluation_label, official_image, wheel_volume
from .official_dns import PINGU_DNS_BRANCH, PINGU_RESOLVER, attach_pingu_resolver


PACKAGE_INDEXES = ('https://pypi.tuna.tsinghua.edu.cn/simple', 'https://mirrors.cloud.tencent.com/pypi/simple',
                   'https://pypi.org/simple')

# ProgramBench overlays each official test archive onto a copy of the compiled
# workspace. Only the candidate is present here. Never exclude names at pytest
# time: an official branch can legitimately supply a file at the very same path.
ISOLATE_CANDIDATE_TESTS = """if [ -d tests ] || [ -d test ]; then
python3 -I -S - <<'PY'
from pathlib import Path
import shutil, tempfile

destination = None
count = 0
for root in (Path('tests'), Path('test')):
    if root.is_symlink() or not root.is_dir():
        continue
    for path in root.rglob('*.py'):
        if not (path.name == 'conftest.py' or path.name.startswith('test_') or path.name.endswith('_test.py')):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        if destination is None:
            destination = Path(tempfile.mkdtemp(prefix='ve-candidate-tests-'))
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(path, target)
        count += 1
print('Isolated candidate test modules:', count)
PY
fi"""

# The controller and the isolated build use different DNS and egress paths.
# Probe only public dependencies, before mounting any submission or test data.
INDEX_CHECK = """
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
import json, socket, subprocess, sys, tempfile, time

def fetch(index):
    with tempfile.TemporaryDirectory() as dest:
        lock = Path(dest) / 'requirements.txt'
        lock.write_text(sys.argv[1])
        start = time.monotonic()
        try:
            socket.getaddrinfo(urlsplit(index).hostname, 443, type=socket.SOCK_STREAM)
            subprocess.run([sys.executable, '-m', 'pip', 'download', '--disable-pip-version-check',
                '--no-cache-dir', '--no-deps', '--require-hashes', '--only-binary=:all:',
                '--retries', '1', '--timeout', '12', '--index-url', index, '-d', dest, '-r', str(lock)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=35, check=True)
            return round(time.monotonic() - start, 3)
        except (OSError, subprocess.SubprocessError):
            return None

indexes = sys.argv[2:]
with ThreadPoolExecutor(max_workers=2) as pool:
    times = dict(zip(indexes[:-1], pool.map(fetch, indexes[:-1])))
if not any(t is not None for t in times.values()):
    times[indexes[-1]] = fetch(indexes[-1])
print(json.dumps(times))
"""


def check_identity(summary):
    candidate = summary['source'].get('binary') or summary['source'].get('script')
    if not candidate:
        return
    actual = summary.get('built_executable_sha256')
    if (actual or summary['status'] == 'scored') and actual != candidate['sha256']:
        summary.update(status='incomplete', fully_resolved=False, passed=0, failed_tests=[],
                       error_code='candidate_mismatch', reason='被测程序与 PR 中的候选文件摘要不一致，已拒绝计分。')


def direct_command(binary):
    sha = binary['sha256']
    if not re.fullmatch('[0-9a-f]{64}', sha):
        raise ValueError('无效的候选 ELF 摘要。')
    return (f"test -f ./{elf.PAYLOAD} && test ! -L ./{elf.PAYLOAD} && "
            f"echo '{sha}  ./{elf.PAYLOAD}' | sha256sum -c - && mv ./{elf.PAYLOAD} ./executable")


def select_index(egress, image, owner):
    lock = (ROOT / 'requirements-eval.lock.txt').read_text().splitlines()
    package = next(row for row in lock if row.startswith('pytest-timeout=='))
    labels = ['--label', 'verification.owner=' + owner] if owner else []
    result = json.loads(docker('run', '--rm', '--pull=never', *labels, *egress.args(),
        '--user', '65534:65534', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--pids-limit', '64', '--memory', '512m', '--tmpfs', '/tmp:rw,noexec,nosuid,size=32m',
        '-e', 'PIP_CONFIG_FILE=/dev/null', '-e', 'PIP_EXTRA_INDEX_URL=', '-e', 'PIP_NO_INDEX=0',
        '-e', 'PIP_FIND_LINKS=', '-e', 'PIP_TRUSTED_HOST=', '--entrypoint', 'python3', image,
        '-c', INDEX_CHECK, package, *PACKAGE_INDEXES, timeout=90))
    reachable = {url: result[url] for url in PACKAGE_INDEXES if isinstance(result.get(url), (int, float))}
    if not reachable:
        raise ValueError('No HTTPS package index supplied the locked wheel via the job network after retry.')
    return min(reachable, key=lambda url: (url == PACKAGE_INDEXES[-1], reachable[url])), result


PACKAGE_PROBE = '''python3 - <<'PY'
from importlib import metadata
import json
import socket
from urllib.request import urlopen

from urllib.parse import urlsplit
import os
index = os.environ['PIP_INDEX_URL'].rstrip('/')
host = urlsplit(index).hostname
addresses = sorted({row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
with urlopen(index + '/pytest-timeout/', timeout=12) as response:
    response.read(64)
    print(json.dumps({'host': host, 'addresses': addresses, 'status': response.status,
                      'tls_verified': True, 'versions': {dist.metadata['Name']: dist.version
                      for dist in metadata.distributions() if dist.metadata['Name'] in
                      {'pip', 'pytest', 'pytest-timeout', 'pytest-xdist', 'pytest-rerunfailures', 'libtmux'}}}))
PY'''
GO_BUILD_CACHE = '/tmp/ve-go-cache/build'
GO_MODULE_CACHE = '/tmp/ve-go-cache/modules'
PYTEST_LONG_ID_STRATEGY = 'legacy'


def record_score(result, instance, expected):
    from programbench.eval.eval_batch import InstanceEvalSummary
    from programbench.utils.load_data import get_active_branches, get_ignored_tests

    active = get_active_branches(instance)
    raw_names = [t.full_name for t in result]
    filtered = result.for_branches(active).without_ignored(get_ignored_tests(instance))
    counts = Counter(t.full_name for t in filtered)
    states = Counter(t.status for t in filtered)
    official = InstanceEvalSummary.from_eval_result(instance['instance_id'], filtered)
    missing = sorted(expected - counts.keys())
    extra = sorted(counts.keys() - expected)
    duplicates = sorted(name for name, n in counts.items() if n > 1)
    complete = bool(expected) and not (missing or extra or duplicates or filtered.error_code
        or filtered.warnings or filtered.test_branch_errors or states['system_error'] or states['not_run'])
    return {'kind': 'programbench_evaluation', 'status': 'scored' if complete else 'incomplete',
            'passed': official.n_resolved,
            'total': len(expected), 'observed': official.n_tests, 'fully_resolved': complete and official.n_resolved == len(expected),
            'raw_records': len(raw_names), 'ignored_records': len(raw_names) - len(filtered), 'states': dict(states),
            'missing': missing, 'extra': extra, 'duplicates': duplicates, 'error_code': filtered.error_code,
            'branch_errors': {k: [e.model_dump() for e in v] for k, v in filtered.test_branch_errors.items()},
            'warnings': filtered.warnings,
            'failed_tests': [{'id': t.full_name, 'status': t.status,
                 'message': str((t.extra or {}).get('message', ''))[:4096]} for t in filtered if t.status != 'passed']}


def evaluate(task, submission, data_dir, out, *, network='none', cpus=2, reference=None, fixture=None,
             egress=None, candidate_image=None, owner=None, sdk_tag=None):
    from programbench.eval import eval as sdk
    from programbench.utils.load_data import get_active_branches, get_ignored_branches, get_ignored_tests

    entry, instance, expected = lookup(task)
    binary = (reference or {}).get('binary')
    if binary and (reference.get('source_kind') != 'binary' or reference.get('submission_sha256') != digest(submission)
                   or binary['sha256'] in instance.get('eval_clean_hashes', [])):
        raise ValueError('ELF 归档校验失败或程序在官方排除列表中。')
    blobs = test_blobs(data_dir, task)
    from .portable_sdk import LinuxJob
    linux = isinstance(egress, LinuxJob)
    if linux:
        image, digests = egress.image, [egress.ref]
    else:
        image, digests = official_image(task, data_dir, candidate_image=candidate_image)
    if sdk_tag:
        tag = sdk_tag.rsplit(':', 1)[1]
        if sdk_tag != 'verification-sdk:' + tag or json.loads(docker('image', 'inspect', sdk_tag))[0]['Id'] != image:
            raise ValueError('SDK image alias no longer matches the verified image.')
    else:
        # Standalone CLI runs have no Agent lease. Scope the alias to this invocation.
        tag = 've-' + uuid.uuid4().hex
    if network not in {'none', 'bridge'}:
        raise ValueError('Official network must be none or bridge.')
    if egress and (fixture or network != 'none'):
        raise ValueError('Select one official network configuration.')
    network_name = egress.network if egress else fixture['network'] if fixture else network
    resolver = fixture.get('resolver_file') if fixture else None
    if linux:
        package = next(row for row in (ROOT / 'requirements-eval.lock.txt').read_text().splitlines()
                       if row.startswith('pytest-timeout=='))
        package_index, index_checks = egress.index(INDEX_CHECK, package, PACKAGE_INDEXES)
    else:
        package_index, index_checks = select_index(egress, image, owner) if egress else (None, {})
    warm_go_cache = bool(not binary and egress and task in egress.go_cache_tasks)

    class ConfiguredEvaluator(sdk.Evaluator):
        test_log = None
        fixed_resolver = False

        def _run_step(self, command, *, env, log_buf, step_name, accept_failure=False, timeout=20):
            # Only replace the compile command in direct mode. ProgramBench 1.2.5
            # still wipes the workspace, filters excluded hashes, stashes the
            # program and verifies its digest on every test branch.
            if binary and step_name == 'compile':
                command, step_name = direct_command(binary), 'stage_direct_elf'
            if egress and step_name == 'run_tests':
                # The frozen test index uses full parameter IDs from older pytest.
                option = f'-o parametrize_long_str_id_strategy={PYTEST_LONG_ID_STRATEGY}'
                command = f'export PYTEST_ADDOPTS="${{PYTEST_ADDOPTS:+$PYTEST_ADDOPTS }}{option}"\n{command}'
            if linux:
                print('Linux guest:', step_name, flush=True)
            return super()._run_step(command, env=env, log_buf=log_buf, step_name=step_name,
                                     accept_failure=accept_failure, timeout=timeout)

        def _compile_executable(self, env, log_buf):
            self._build_candidate(env, log_buf)
            if not binary:
                self._run_step(ISOLATE_CANDIDATE_TESTS, env=env, log_buf=log_buf,
                               step_name='isolate_candidate_tests', timeout=30)

        def _build_candidate(self, env, log_buf):
            if not egress:
                return super()._compile_executable(env, log_buf)
            self._run_step(PACKAGE_PROBE, env=env, log_buf=log_buf, step_name='build_egress_probe', timeout=30)
            if warm_go_cache:
                self._run_step(f'mkdir -p {GO_BUILD_CACHE} {GO_MODULE_CACHE}', env=env, log_buf=log_buf,
                               step_name='create_go_runtime_cache')
            # 1.2.5 otherwise overwrites resolv.conf around compile.sh. Keep
            # the stock preparation, compilation and scoring code on this path.
            with (patch.object(sdk, 'block_build_internet_dns', lambda env: None),
                  patch.object(sdk, 'restore_build_internet_dns', lambda env: None)):
                super()._compile_executable(env, log_buf)
            if warm_go_cache:
                # Match the Go toolchain and cgo defaults used at test time.
                self._run_step('go version && go list -deps -export std >/dev/null', env=env, log_buf=log_buf,
                               step_name='prepare_go_runtime_cache', timeout=300)
            # Some official branch scripts install pytest but inherit the task
            # image's older, automatically loaded libtmux plugin. Install the
            # compatible test tools before the SDK snapshots the build image.
            locked = '/opt/ve-pip-constraints.txt' if linux else '/run/ve-pip-constraints.txt'
            self._run_step(f'PIP_CONSTRAINT={locked} '
                           'python3 -m pip install -q pytest pytest-timeout libtmux',
                           env=env, log_buf=log_buf, step_name='prepare_online_test_dependencies', timeout=180)

        def _new_env(self, image, *, serial_pytest=False):
            if linux:
                if self.fixed_resolver:
                    raise ValueError('This test requires the Docker fixed-address DNS fixture.')
                env = egress.environment(image, serial_pytest)
            else:
                resolver_args = egress.resolver_mount() if egress and not self.fixed_resolver else []
                with patch.object(sdk, 'DOCKER_RUN_ARGS', [*sdk.DOCKER_RUN_ARGS, *resolver_args]):
                    env = super()._new_env(image, serial_pytest=serial_pytest)
            try:
                if self.fixed_resolver:
                    attach_pingu_resolver(docker, env.container_id, egress.gateway)
                    self._run_step(f"printf 'nameserver {PINGU_RESOLVER}\\noptions timeout:5 attempts:2\\n' > /etc/resolv.conf\n"
                                   f'getent ahostsv4 {urlsplit(package_index).hostname}', env=env, log_buf=self.test_log,
                                   step_name='fixed_resolver_probe', timeout=20)
                if egress and self.test_log is not None:
                    self._run_step(PACKAGE_PROBE, env=env, log_buf=self.test_log, step_name='test_egress_probe',
                                   timeout=30, accept_failure=True)
                return env
            except BaseException:
                env.cleanup()
                raise

        def _copy_file_from_container(self, *, env, log_buf, container_path, step_name, timeout=60):
            if linux:
                import shlex
                return self._run_step('cat -- ' + shlex.quote(container_path), env=env, log_buf=log_buf,
                                      step_name=step_name, timeout=timeout)['output']
            return super()._copy_file_from_container(env=env, log_buf=log_buf, container_path=container_path,
                                                     step_name=step_name, timeout=timeout)

        def _run_test_branch(self, branch, image, log_buf, *, serial_pytest=False):
            args = list(sdk.DOCKER_RUN_ARGS)
            if resolver:
                # The offline fixture's SDK build still owns its resolver.
                args.extend(['--mount', f'type=bind,src={resolver},dst=/etc/resolv.conf,readonly'])
            if egress:
                args.extend(['-e', 'PIP_CONSTRAINT=/run/ve-pip-constraints.txt',
                             '-e', f'PYTEST_XDIST_AUTO_NUM_WORKERS={1 if serial_pytest else egress.pytest_workers}'])
            self.test_log = log_buf
            self.fixed_resolver = bool(egress and task == 'sheepla__pingu.926d475' and branch == PINGU_DNS_BRANCH)
            try:
                with patch.object(sdk, 'DOCKER_RUN_ARGS', args):
                    return super()._run_test_branch(branch, image, log_buf, serial_pytest=serial_pytest)
            finally:
                self.test_log = None
                self.fixed_resolver = False

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        if linux:
            stack.enter_context(patch.object(sdk, 'remove_image', egress.remove))
        elif not sdk_tag:
            from .lifecycle import remove_ref
            alias = 'verification-sdk:' + tag
            docker('tag', image, alias)
            stack.callback(remove_ref, alias, image)
        volume = None if egress else stack.enter_context(wheel_volume(data_dir, owner=owner))
        args = ['--pull', 'never', '--memory', '4g', '--memory-swap', '4g',
                '--pids-limit', '512', '--cap-drop', 'SYS_PTRACE', '--label', evaluation_label(out)]
        if owner:
            args.extend(['--label', 'verification.owner=' + owner])
        if egress and not linux:
            constraints = Path(egress.resolver).with_name('pip-constraints.txt')
            args.extend(egress.args(mount_resolver=False))
            args.extend(['--security-opt', 'no-new-privileges',
                         '--mount', f'type=bind,src={constraints},dst=/run/ve-pip-constraints.txt,readonly',
                         '-e', 'PIP_NO_INDEX=0', '-e', f'PIP_INDEX_URL={package_index}',
                         '-e', 'PIP_EXTRA_INDEX_URL=', '-e', 'PIP_FIND_LINKS=', '-e', 'PIP_RETRIES=2',
                         '-e', 'PIP_DEFAULT_TIMEOUT=15', '-e', 'PIP_DISABLE_PIP_VERSION_CHECK=1'])
            if warm_go_cache:
                args.extend(['-e', f'GOCACHE={GO_BUILD_CACHE}', '-e', f'GOMODCACHE={GO_MODULE_CACHE}'])
        else:
            args.extend(['--network', network_name])
        if fixture:
            args.extend(['--dns', fixture['dns']])
            if workers := fixture.get('pytest_workers'):
                args.extend(['-e', f'PYTEST_XDIST_AUTO_NUM_WORKERS={workers}'])
            if ca := fixture.get('ca_volume'):
                certificate = '/opt/ve-fixture-ca/ca.pem'
                args.extend(['--mount', f'type=volume,src={ca},dst=/opt/ve-fixture-ca,readonly'])
                for variable in ('SSL_CERT_FILE', 'CURL_CA_BUNDLE', 'REQUESTS_CA_BUNDLE'):
                    args.extend(['-e', f'{variable}={certificate}'])
        if volume:
            # The SDK retry shim imports pytest_timeout even when the test
            # branch's own environment has not installed that plugin. Some
            # task images also carry an older incompatible libtmux plugin.
            plugins = '/opt/ve-wheels/pytest_timeout-2.4.0-py3-none-any.whl:/opt/ve-wheels/libtmux-0.62.0-py3-none-any.whl'
            args.extend(['--mount', f'type=volume,src={volume},dst=/opt/ve-wheels,readonly',
                         '-e', 'PIP_NO_INDEX=1', '-e', 'PIP_FIND_LINKS=/opt/ve-wheels',
                         '-e', f'PYTHONPATH={plugins}'])
        with patch.object(sdk, 'DOCKER_RUN_ARGS', [*sdk.DOCKER_RUN_ARGS, *args]):
            active = get_active_branches(instance)
            runner = ConfiguredEvaluator if resolver or egress or binary else sdk.Evaluator
            result = runner(tests_branches=active,
                tests_by_branch={b: instance['branches'][b]['tests'] for b in active},
                ignored_tests=get_ignored_tests(instance), ignored_branches=get_ignored_branches(instance),
                image_name='verification-sdk', image_tag=tag, solution_branch='direct-elf' if binary else 'submission',
                submission_archive=Path(submission).resolve(), blob_dir=blobs,
                remove_hashes=instance.get('eval_clean_hashes', []), instance_id=task,
                docker_cpus=cpus, branch_workers=1, branch_retries=1).run()
    (out / 'evaluation.json.gz').write_bytes(gzip.compress(result.model_dump_json().encode(), mtime=0))
    junit = out / 'junit'
    junit.mkdir(exist_ok=True)
    for row in result.log:
        if row.get('step') == 'results_read' and row.get('returncode') == 0 and row.get('branch') in entry['branches']:
            (junit / (row['branch'] + '.xml.gz')).write_bytes(gzip.compress(row['output'].encode(), mtime=0))
    summary = record_score(result, instance, expected)
    verified = sum(row.get('step') == 'verify_executable_hash' and row.get('returncode') == 0
                   and row.get('output', '').split()[:1] == [result.executable_hash] for row in result.log)
    provenance = {'task': task, 'programbench_version': LOCK['programbench_version'],
                  'executable_checks': verified,
                  'test_revision': LOCK['test_revision'], 'test_metadata_sha256': digest(metadata_path(data_dir, task)),
                  'image_id': image, 'repo_digests': digests,
                  'source': reference or {}, 'built_executable_sha256': result.executable_hash,
                  'staged_submission_sha256': digest(submission), 'active_branches': active,
                  'network': network_name, 'offline_wheels': bool(volume),
                  'model_calls': int(bool((reference or {}).get('selection')))}
    if fixture:
        provenance['network_fixture'] = {key: value for key, value in fixture.items() if key != 'resolver_file'}
    if egress:
        provenance['pytest_parametrize_long_str_id_strategy'] = PYTEST_LONG_ID_STRATEGY
        provenance['network_egress'] = {'type': 'linux-guest-http' if linux else 'http-connect-and-doh', 'gateway': egress.gateway,
            'pytest_workers': egress.pytest_workers, 'pypi_index': package_index,
            'wheel_download_seconds': index_checks,
            'probes': [{'step': row['step'], 'exit_code': row['returncode'], 'output': row['output'][:1600]}
                       for row in result.log if row.get('step') in ('build_egress_probe', 'test_egress_probe', 'fixed_resolver_probe')]}
        if task == 'sheepla__pingu.926d475' and PINGU_DNS_BRANCH in active:
            provenance['network_egress']['fixed_resolver'] = {'address': PINGU_RESOLVER, 'branch': PINGU_DNS_BRANCH}
    if warm_go_cache:
        preparation = next((row for row in result.log if row['step'] == 'prepare_go_runtime_cache'), {})
        provenance['go_cache'] = {'build': GO_BUILD_CACHE, 'modules': GO_MODULE_CACHE,
                                  'exit_code': preparation.get('returncode'),
                                  'toolchain_output': preparation.get('output', '').strip()[:500]}
    if summary['error_code'] == 'compile_failed' and result.error_details:
        summary['compiler'] = str(result.error_details)[-1200:]
    summary.update(provenance)
    check_identity(summary)
    headline = (f"{summary['passed']}/{summary['total']} 通过" if summary['status'] == 'scored'
                else f"评测不完整，已记录 {summary['observed']}/{summary['total']} 项")
    title = 'ProgramBench 官方用例直接评测（ELF，未验证源码构建）' if binary else 'ProgramBench 官方评测'
    lines = ['# ' + title, '', headline, '',
             f'- 任务 `{task}`', f'- 被测提交 `{provenance["source"].get("commit", "local archive")}`',
             f'- 官方版 `{LOCK["programbench_version"]}`，测试快照 `{LOCK["test_revision"]}`',
             f'- 镜像 `{image}`，网络 `{network_name}`，交付入口识别调用模型 {provenance["model_calls"]} 次',
             f'- 原始记录 {summary["raw_records"]} 项，有效分支 {len(active)} 个',
             f'- 缺失 {len(summary["missing"])}，额外 {len(summary["extra"])}，重复 {len(summary["duplicates"])}',
             '', '完整断言与失败证据见 `summary.json`、`evaluation.json.gz` 和 `junit/`。', '']
    (out / 'report.md').write_text('\n'.join(lines))
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    return summary
