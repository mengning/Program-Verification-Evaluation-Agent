"""This worker runs inside a disposable task container with no credentials or network."""
import base64
from contextlib import ExitStack
import errno
from functools import partial
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile


MAX_OBSERVED_FILE = 1024 * 1024


def limit_files(size, address_space_mib=None):
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
    if address_space_mib is not None:
        memory = address_space_mib * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))


def process_file_limit(env):
    # The observation size is checked separately. Profiling writes its own files.
    if 'LLVM_PROFILE_FILE' in env or 'GOCOVERDIR' in env:
        return 16 * 1024 * 1024
    return MAX_OBSERVED_FILE


def stop_group(process, first_signal=signal.SIGKILL, *, grace=1):
    for sig in (first_signal, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=grace if sig == first_signal else 1)
            break
        except subprocess.TimeoutExpired:
            continue


def input_bytes(value):
    return base64.b64decode(value['base64'], validate=True) if isinstance(value, dict) else value.encode()


def invoke(executable, step, workspace, env):
    limit = process_file_limit(env)
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, ExitStack() as descriptors:
        stdin = subprocess.PIPE
        stdin_mode = step.get('stdin_mode')
        if stdin_mode == 'file':
            stdin = descriptors.enter_context(tempfile.TemporaryFile())
            stdin.write(input_bytes(step['stdin']))
            stdin.seek(0)
        write_end = None
        if step.get('stdout') == 'closed_pipe':
            read_end, write_end = os.pipe()
            os.close(read_end)
            descriptors.callback(os.close, write_end)
        elif step.get('stdout') == 'full_device':
            write_end = os.open('/dev/full', os.O_WRONLY)
            descriptors.callback(os.close, write_end)
        process = subprocess.Popen([executable, *step['argv']], cwd=workspace, env=env, stdin=stdin,
                                   stdout=stdout if write_end is None else write_end, stderr=stderr,
                                   start_new_session=True,
                                   preexec_fn=partial(limit_files, limit, step.get('address_space_mib')))
        payload = None if stdin_mode else input_bytes(step['stdin'])
        try:
            if 'interrupt_ms' in step:
                try:
                    process.communicate(payload, timeout=step['interrupt_ms'] / 1000)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    process.communicate(timeout=5)
            else:
                process.communicate(payload, timeout=step.get('timeout_seconds', 5))
        except subprocess.TimeoutExpired:
            stop_group(process)
            return {'error': 'timeout'}
        stdout.seek(0)
        stderr.seek(0)
        outs = [stdout.read(65536), stderr.read(65536)]
    if process.returncode < 0 or any(len(data) >= 65536 for data in outs):
        return {'error': 'signal_or_output_limit'}
    return {'exit': process.returncode, 'stdout': base64.b64encode(outs[0]).decode(),
            'stderr': base64.b64encode(outs[1]).decode()}


def file_state(workspace, name, assertion):
    path = workspace / name
    try:
        if not path.parent.resolve().is_relative_to(workspace):
            return 'other'
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return 'missing'
    if stat.S_ISDIR(info.st_mode):
        return 'directory'
    if not stat.S_ISREG(info.st_mode):
        return 'other'
    if assertion == 'presence':
        return 'file'
    if assertion == 'mode':
        return f'mode:{stat.S_IMODE(info.st_mode):04o}'
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        data = stream.read(MAX_OBSERVED_FILE + 1)
    if len(data) > MAX_OBSERVED_FILE:
        raise ValueError('observed_file_too_large')
    if assertion == 'lines':
        return f'lines:{len(data.splitlines())}'
    if assertion == 'paths':
        data = data.replace(os.fsencode(workspace) + b'/', b'<workspace>/')
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def file_snapshot(workspace):
    files = {}
    visited = 0
    for parent, directories, names in os.walk(workspace):
        visited += len(directories) + len(names)
        if visited > 64:
            return None
        for name in names:
            path = Path(parent, name).relative_to(workspace).as_posix()
            try:
                state = file_state(workspace, path, 'content')
            except (OSError, ValueError, RuntimeError):
                continue
            if state.startswith('sha256:'):
                files[path] = state
    return files


DIAGNOSTIC_TIMESTAMP = re.compile(rb'(?im)^\d{4}[-/]\d\d[-/]\d\d[ T]\d\d:\d\d:\d\d'
                                  rb'(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?[ \t]+'
                                  rb'(?=[^\r\n]*\b(?:error|invalid|failed|parse|unexpected|cannot|missing|eof)\b)')
GO_LOG_TIMESTAMP = re.compile(rb'(?m)^((?:\[[^\]\r\n]{1,32}\][ \t]+)?)'
                              rb'\d{4}/\d\d/\d\d \d\d:\d\d:\d\d(?:\.\d{1,9})?[ \t]+')
RUST_PANIC_PID = re.compile(rb"(?m)^(thread '[^'\r\n]{1,80}') \(\d{1,10}\)( panicked at )")


def normalize_diagnostics(value, style='diagnostic_timestamp'):
    if 'steps' in value:
        return {**value, 'steps': [normalize_diagnostics(step, style) for step in value['steps']]}
    if not value.get('stderr'):
        return value
    raw = base64.b64decode(value['stderr'])
    if style == 'go_log_timestamp':
        cleaned = GO_LOG_TIMESTAMP.sub(rb'\1', raw)
    elif style == 'rust_panic_pid':
        cleaned = RUST_PANIC_PID.sub(rb'\1\2', raw)
    else:
        cleaned = DIAGNOSTIC_TIMESTAMP.sub(b'', raw)
    return {**value, 'stderr': base64.b64encode(cleaned).decode()} if cleaned != raw else value


def execute(executable, case, profile=None, *, find_effects=False, profiler='gcov'):
    try:
        value = execute_raw(executable, case, profile, find_effects=find_effects, profiler=profiler)
    except OSError as error:
        if error.errno != errno.ENOTEMPTY:
            raise
        return {'error': 'workspace_cleanup_failed'}
    style = case.get('stderr_normalizer')
    return normalize_diagnostics(value, style) if style else value


def normalize_workspace_paths(value, workspace):
    prefix = re.compile(re.escape(os.fsencode(workspace)) + rb"(?=$|[/\s:'\"])")
    result = dict(value)
    for channel in ('stdout', 'stderr'):
        if data := value.get(channel):
            cleaned = prefix.sub(b'<workspace>', base64.b64decode(data))
            result[channel] = base64.b64encode(cleaned).decode()
    return result


def execute_raw(executable, case, profile=None, *, find_effects=False, profiler='gcov'):
    with tempfile.TemporaryDirectory(prefix='probe-') as temp:
        workspace = Path(temp)
        for name, body in case.get('files', {}).items():
            path = workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(body, dict):
                path.write_bytes(base64.b64decode(body['base64'], validate=True))
            else:
                path.write_text(body, encoding='utf-8')
            if 'steps' in case:
                os.utime(path, (946684800, 946684800))
        env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': temp, 'LC_ALL': 'C.UTF-8', 'TERM': 'dumb'}
        if profile:
            if profiler == 'go':
                env['GOCOVERDIR'] = str(profile)
            elif profiler in ('llvm', 'llvm-continuous'):
                pattern = '%p-%m%c.profraw' if profiler == 'llvm-continuous' else '%p-%m.profraw'
                env['LLVM_PROFILE_FILE'] = str(profile / pattern)
            else:
                env.update(GCOV_PREFIX=str(profile), GCOV_PREFIX_STRIP='1')
        def observed(step):
            value = invoke(executable, step, workspace, env)
            return normalize_workspace_paths(value, workspace) if case.get('workspace_paths') else value

        if 'steps' not in case:
            before = file_snapshot(workspace) if find_effects else None
            value = observed(case)
            if before is not None and 'error' not in value and (
                    after := file_snapshot(workspace)) is not None:
                changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
                if 0 < len(changed) <= 6:
                    value['discovered_watch'] = dict.fromkeys(changed, 'content')
            return value
        observations = []
        for step in case['steps']:
            value = observed(step)
            if 'error' in value:
                return value
            try:
                value['files'] = {name: file_state(workspace, name, assertion)
                                  for name, assertion in case['watch'].items()}
            except (OSError, ValueError, RuntimeError):
                return {'error': 'file_observation_error'}
            observations.append(value)
        return {'steps': observations}


def gcov_measurement(source, counters, output, *, branches=False):
    """Read maintained source lines and optional branch edges, including zero hits."""
    notes = list(source.rglob('*.gcno'))
    if not notes:
        raise ValueError('No GCC coverage notes')
    output.mkdir()
    for note in notes:
        relative = note.relative_to(source)
        counter = counters / relative.with_suffix('.gcda')
        counter.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(note, counter.with_suffix('.gcno'))
    args = ['-j', '-b'] if branches else ['-j']
    subprocess.run(['gcov', *args, *[str(counters / p.relative_to(source)) for p in notes]], cwd=output,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
    measured, hit = set(), set()
    edges, taken = set(), set()
    for report in output.glob('*.gcov.json.gz'):
        with gzip.open(report, 'rt') as stream:
            result = json.load(stream)
        cwd = Path(result.get('current_working_directory') or source)
        for file in result['files']:
            try:
                path = (cwd / file['file']).resolve().relative_to(source)
            except ValueError:
                continue
            if any(part in {'vendor', 'third_party', 'node_modules'} for part in path.parts):
                continue
            for line in file['lines']:
                key = f"{path}:{line['line_number']}"
                measured.add(key)
                if line['count']:
                    hit.add(key)
                if branches:
                    for index, edge in enumerate(line.get('branches', [])):
                        if not edge.get('throw'):
                            branch = f"{key}:{report.name.removesuffix('.gcov.json.gz')}:{index}"
                            edges.add(branch)
                            if edge['count']:
                                taken.add(branch)
    if not measured:
        raise ValueError('No source lines in GCC output')
    return {'measured': sorted(measured), 'hit': sorted(hit),
            'measured_branches': sorted(edges), 'hit_branches': sorted(taken)}


def gcov_lines(source, counters, output):
    result = gcov_measurement(source, counters, output)
    return result['measured'], result['hit']


def go_measurement(source, counters, output):
    if not any(counters.glob('covmeta.*')) or not any(counters.glob('covcounters.*')):
        return [], []
    subprocess.run(['go', 'tool', 'covdata', 'textfmt', '-i=' + str(counters), '-o=' + str(output)],
                   check=True, timeout=20, capture_output=True)
    module = re.search(r'(?m)^module[ \t]+(\S+)', (source / 'go.mod').read_text())[1] + '/'
    measured, hit = set(), set()
    for line in output.read_text().splitlines():
        record = re.fullmatch(r'(.+):(\d+\.\d+,\d+\.\d+) (\d+) (\d+)', line)
        if not record or not record[1].startswith(module):
            continue
        path = record[1][len(module):]
        if not (source / path).is_file() or 'vendor' in Path(path).parts:
            continue
        slots = {f'{path}:{record[2]}#{i}' for i in range(int(record[3]))}
        measured.update(slots)
        if int(record[4]):
            hit.update(slots)
    return sorted(measured), sorted(hit)


def llvm_measurement(source, executable, counters, output):
    profiles = sorted(counters.glob('*.profraw'))
    if not profiles:
        return [], []
    subprocess.run(['llvm-profdata', 'merge', '-sparse', *map(str, profiles), '-o', str(output)],
                   check=True, timeout=25, capture_output=True)
    result = subprocess.run(['llvm-cov', 'export', '-format=lcov', '-skip-functions', '-skip-branches', '-skip-expansions',
                             '-instr-profile=' + str(output), str(executable)],
                            check=True, timeout=25, capture_output=True, text=True).stdout
    measured, hit = set(), set()
    path = None
    for line in result.splitlines():
        if line.startswith('SF:'):
            candidate = Path(line[3:])
            candidate = (source / candidate).resolve()
            path = candidate.relative_to(source) if candidate.is_relative_to(source) else None
            if path and any(part in ('vendor', 'target', 'third_party') for part in path.parts):
                path = None
        elif path and line.startswith('DA:'):
            number, count, *rest = line[3:].split(',')
            mark = f'{path}:{number}'
            measured.add(mark)
            if int(count):
                hit.add(mark)
    return sorted(measured), sorted(hit)


def profile_measurement(executable, counters, output, profiler, *, branches=False):
    source = Path(executable).parent
    if profiler in (True, 'gcov'):
        return gcov_measurement(source, counters, output, branches=branches)
    if profiler == 'go':
        measured, hit = go_measurement(source, counters, output)
    elif profiler in ('llvm', 'llvm-continuous'):
        measured, hit = llvm_measurement(source, executable, counters, output)
    else:
        raise ValueError('Unknown source coverage profiler.')
    return {'measured': measured, 'hit': hit, 'measured_branches': [], 'hit_branches': []}


def batch(executable, job):
    results = []
    inventory = False
    for case in job['cases']:
        if not job['coverage']:
            observed = execute(executable, case, find_effects=job.get('find_effects', False))
            watch = observed.pop('discovered_watch', None)
            results.append({'observed': observed, **({'watch': watch} if watch else {})})
            continue
        with tempfile.TemporaryDirectory(prefix='measure-') as temp:
            root = Path(temp)
            counters = root / 'counters'
            counters.mkdir()
            profiler = job['coverage']
            value = execute(executable, case, counters, profiler=profiler)
            if 'error' in value:
                results.append({'observed': value})
                continue
            measured = profile_measurement(executable, counters, root / 'reports', profiler, branches=job.get('branches', False))
            if inventory:
                measured['measured'] = []
                measured['measured_branches'] = []
            inventory = inventory or bool(measured['measured'])
            results.append({'observed': value, **measured})
    return results


if __name__ == '__main__':
    job = json.load(sys.stdin)
    result = batch(sys.argv[1], job) if 'cases' in job else execute(sys.argv[1], job)
    print(json.dumps(result))
