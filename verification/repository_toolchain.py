"""Discover offline Go and Rust CLI builds from their own package declarations."""
import os
from pathlib import PurePosixPath
import re
import shlex
import tomllib


COMMAND = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
GO_PACKAGE = re.compile(r'\.(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*){0,3}')
PROFILERS = {
    'make-c': 'gcov', 'cmake-native': 'gcov', 'configure-make': 'gcov',
    'go-module': 'go', 'cargo-bin': 'llvm',
}


def coverage_profiler(recipe):
    profiler = PROFILERS.get(recipe['kind'])
    if profiler == 'llvm' and os.getenv('VE_LLVM_CONTINUOUS') == '1':
        return 'llvm-continuous'
    return profiler
GCOV_EXIT_SOURCE = """extern void __gcov_dump(void);
extern void __real__exit(int) __attribute__((noreturn));
void __wrap__exit(int code) {
    __gcov_dump();
    __real__exit(code);
}
"""
GCOV_HANGUP_SOURCE = """#include <pthread.h>
#include <signal.h>

extern void __gcov_dump(void);
static sigset_t watched;

static void *flush_on_hangup(void *unused) {
    int received;
    if (sigwait(&watched, &received) == 0) {
        __gcov_dump();
        pthread_sigmask(SIG_UNBLOCK, &watched, 0);
        raise(received);
    }
    return 0;
}

__attribute__((constructor)) static void watch_hangup(void) {
    pthread_t thread;
    sigemptyset(&watched);
    sigaddset(&watched, SIGHUP);
    if (pthread_sigmask(SIG_BLOCK, &watched, 0) == 0) {
        if (pthread_create(&thread, 0, flush_on_hangup, 0) == 0)
            pthread_detach(thread);
        else
            pthread_sigmask(SIG_UNBLOCK, &watched, 0);
    }
}
"""


def discover_module(files, read):
    if 'go.mod' in files:
        module = re.search(r'(?m)^module[ \t]+([^\s]+)', read('go.mod'))
        module_path = PurePosixPath(module[1]) if module else None
        if module_path and re.fullmatch(r'v[2-9][0-9]*|v1[0-9]+', module_path.name):
            module_path = module_path.parent
        if module_path and COMMAND.fullmatch(target := module_path.name):
            packages = set()
            for name in files:
                path = PurePosixPath(name)
                parent = path.parent.as_posix()
                if (path.suffix == '.go' and not path.name.endswith('_test.go')
                        and (parent == '.' or parent.startswith('cmd/'))
                        and re.search(r'(?m)^\s*package\s+main\b', read(name))):
                    packages.add(parent)
            selected = next((p for p in ('.', 'cmd/' + target) if p in packages), None)
            if selected is None and len(packages) == 1:
                selected = next(iter(packages))
            if selected:
                package = '.' if selected == '.' else './' + selected
                if GO_PACKAGE.fullmatch(package):
                    return {'kind': 'go-module', 'target': target, 'package': package}
    if 'Cargo.toml' in files and 'Cargo.lock' in files:
        manifest = tomllib.loads(read('Cargo.toml'))
        target = cargo_binary(manifest, files)
        if target is None and 'package' not in manifest and 'workspace' in manifest:
            workspace = manifest['workspace']
            members = workspace.get('default-members', workspace.get('members', []))
            targets = set()
            for member in members:
                if not re.fullmatch(r'[\w.-]+(?:/[\w.-]+){0,2}', member):
                    continue
                prefix = member + '/'
                if prefix + 'Cargo.toml' in files:
                    candidates = {name[len(prefix):] for name in files if name.startswith(prefix)}
                    binary = cargo_binary(tomllib.loads(read(prefix + 'Cargo.toml')), candidates)
                    if binary:
                        targets.add(binary)
            if len(targets) == 1:
                target = targets.pop()
        if target:
            return {'kind': 'cargo-bin', 'target': target}
    return None


def cargo_binary(manifest, files):
    package = manifest.get('package', {})
    explicit = [b for b in manifest.get('bin', []) if isinstance(b, dict)]
    paths = {b.get('path') for b in explicit}
    binaries = {b.get('name') for b in explicit}
    if package.get('autobins', True):
        if 'src/main.rs' in files and 'src/main.rs' not in paths:
            binaries.add(package.get('name'))
        for path in files:
            if path not in paths and (match := re.fullmatch(r'src/bin/([^/]+?)(?:\.rs|/main\.rs)', path)):
                binaries.add(match[1])
    binaries = {b for b in binaries if isinstance(b, str) and COMMAND.fullmatch(b)}
    target = package.get('default-run') or package.get('name')
    if target in binaries:
        return target
    return next(iter(binaries)) if len(binaries) == 1 else None


def discover_native_project(files, read):
    """Discover executables declared by CMake and by configure-based Make builds."""
    if 'CMakeLists.txt' in files:
        declaration = read('CMakeLists.txt')
        candidates = list(dict.fromkeys(re.findall(r'(?im)^[ \t]*add_executable\s*\(\s*([\w.-]+)', declaration)))
        candidates = [name for name in candidates if COMMAND.fullmatch(name)]
        project = re.search(r'(?im)^[ \t]*project\s*\(\s*([\w.-]+)', declaration)
        target = next((name for name in candidates if project and name.casefold() == project[1].casefold()), None)
        if target is None and len(candidates) == 1:
            target = candidates[0]
        if target:
            dependencies = sorted(set(re.findall(r'(?im)^[ \t]*FetchContent_Declare\s*\(\s*([a-z][a-z0-9_]{0,39})',
                                                  declaration)))
            return {'kind': 'cmake-native', 'target': target, 'dependencies': dependencies}
    if not {'configure', 'configure.ac'} & set(files):
        return None
    outputs = []
    for name in sorted(files):
        path = PurePosixPath(name)
        if path.name != 'Makefile.am' or len(path.parts) > 2:
            continue
        for listing in re.findall(r'(?m)^[ \t]*bin_PROGRAMS\s*=\s*([^\n]+)', read(name)):
            outputs.extend((path.parent / binary).as_posix() for binary in listing.split() if COMMAND.fullmatch(binary))
    if not outputs and 'configure' in files:
        outputs = [PurePosixPath(name).stem for name in sorted(files)
                   if re.fullmatch(r'[\w.-]+\.c', name) and re.search(r'\bmain\s*\(', read(name))]
    outputs = list(dict.fromkeys(outputs))
    if len(outputs) == 1:
        output = PurePosixPath(outputs[0])
        return {'kind': 'configure-make', 'target': output.name, 'output': output.as_posix(),
                'bootstrap': 'configure' not in files}
    return None


def module_build(recipe, coverage):
    kind = recipe['kind']
    target = recipe.get('target')
    if not isinstance(target, str) or not COMMAND.fullmatch(target):
        raise ValueError('Invalid stored module target.')
    if kind == 'go-module':
        package = recipe.get('package')
        if set(recipe) != {'kind', 'target', 'package'} or not isinstance(package, str) or not GO_PACKAGE.fullmatch(package):
            raise ValueError('Invalid stored Go package.')
        flags = ['-cover', '-covermode=count'] if coverage else []
        return shlex.join(['env', 'GOPROXY=off', 'GOTOOLCHAIN=local', 'GOCACHE=/tmp/ve-go-build',
                           'go', 'build', *flags, '-o', 'executable', package]) + ' && rm -rf /tmp/ve-go-build'
    if kind != 'cargo-bin' or set(recipe) != {'kind', 'target'}:
        raise ValueError('Invalid stored Cargo recipe.')
    flags = []
    if coverage:
        compiler = 'RUSTFLAGS=-C instrument-coverage'
        if coverage_profiler(recipe) == 'llvm-continuous':
            compiler += ' -C llvm-args=-runtime-counter-relocation'
        flags = [compiler, 'LLVM_PROFILE_FILE=/tmp/ve-cargo-build/build-%p-%m.profraw']
    select = ('if command -v rustup >/dev/null 2>&1; then '
              'toolchain=$(cd / && rustup show active-toolchain) && '
              'export RUSTUP_TOOLCHAIN="${toolchain%% *}" || exit; fi; ')
    command = shlex.join(['env', 'CARGO_PROFILE_RELEASE_LTO=false', 'CARGO_PROFILE_RELEASE_CODEGEN_UNITS=4', *flags,
                          'cargo', 'build', '--locked', '--offline', '--release', '--bin', target, '--target-dir', '/tmp/ve-cargo-build'])
    return select + command + ' && ' + shlex.join(['cp', '--', '/tmp/ve-cargo-build/release/' + target, 'executable']) + ' && rm -rf /tmp/ve-cargo-build'


def native_project_build(recipe, coverage, *, source_root='/ve-source'):
    kind, target = recipe['kind'], recipe.get('target')
    if not isinstance(target, str) or not COMMAND.fullmatch(target):
        raise ValueError('Invalid native executable target.')
    if kind == 'cmake-native':
        dependencies = recipe.get('dependencies')
        if (set(recipe) != {'kind', 'target', 'dependencies'} or not isinstance(dependencies, list)
                or len(dependencies) > 32 or any(not isinstance(name, str) or
                   not re.fullmatch(r'[a-z][a-z0-9_]{0,39}', name) for name in dependencies)):
            raise ValueError('Invalid CMake build declaration.')
        path = source_root + '/.ve-build'
        prefix = ''
        flags = ['-DCMAKE_C_FLAGS=-O0 --coverage', '-DCMAKE_CXX_FLAGS=-O0 --coverage',
                 '-DCMAKE_EXE_LINKER_FLAGS=--coverage'] if coverage else []
        if coverage and os.getenv('VE_GCOV_HUP_CAPTURE') == '1':
            prefix = ('printf %s ' + shlex.quote(GCOV_HANGUP_SOURCE) + ' >/tmp/ve-profile-hup.c && '
                      'gcc -pthread -c /tmp/ve-profile-hup.c -o /tmp/ve-profile-hup.o && ')
            flags[1] += ' -fprofile-update=atomic'
            flags[2] += ' /tmp/ve-profile-hup.o -pthread'
        setup = ['cmake', '-S', '.', '-B', path, f'-DCMAKE_RUNTIME_OUTPUT_DIRECTORY={path}/bin',
                 '-DFETCHCONTENT_FULLY_DISCONNECTED=ON', *flags]
        setup.extend(f'-DFETCHCONTENT_SOURCE_DIR_{name.upper()}=/opt/ve-cmake/{name}' for name in dependencies)
        compile_target = ['env', 'SOURCE_DATE_EPOCH=946684800', 'cmake', '--build', path,
                          '--target', target, '--parallel', '2']
        steps = (setup, compile_target, ['cp', '--', path + '/bin/' + target, 'executable'])
        return prefix + ' && '.join(map(shlex.join, steps))
    output = recipe.get('output')
    if (kind != 'configure-make' or set(recipe) != {'kind', 'target', 'output', 'bootstrap'}
            or type(recipe['bootstrap']) is not bool or not isinstance(output, str)
            or not all(COMMAND.fullmatch(part) for part in output.split('/'))
            or output.split('/')[-1] != target or len(output.split('/')) > 2):
        raise ValueError('Invalid configure build declaration.')
    steps = [['autoreconf', '-fi']] if recipe['bootstrap'] else []
    flags = ['env', 'CFLAGS=-O0 --coverage', 'LDFLAGS=--coverage'] if coverage else []
    prefix = ''
    if coverage and os.getenv('VE_GCOV_EXIT_CAPTURE') == '1':
        prefix = ('printf %s ' + shlex.quote(GCOV_EXIT_SOURCE) + ' >/tmp/ve-profile-exit.c && '
                  'gcc -c /tmp/ve-profile-exit.c -o /tmp/ve-profile-exit.o && ')
        flags[-1] += ' /tmp/ve-profile-exit.o -Wl,--wrap=_exit'
    steps.extend(([*flags, 'sh', './configure'], [*flags, 'make', '-j2'], ['cp', '--', output, 'executable']))
    return prefix + ' && '.join(map(shlex.join, steps))
