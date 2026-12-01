"""Validate and repackage source without extracting an untrusted archive on the host."""
import gzip
import hashlib
import io
from pathlib import Path, PurePosixPath
import tarfile

MAX_COMPRESSED = 32 * 1024 * 1024
MAX_SOURCE = 160 * 1024 * 1024
MAX_FILES = 16_000


def safe_path(name):
    if not isinstance(name, str):
        raise ValueError('Expected a relative source path.')
    p = PurePosixPath(name)
    if (not p.parts or p.is_absolute() or '..' in p.parts or '\\' in name
            or any(ord(c) < 32 for c in name) or len(name) > 300):
        raise ValueError('Unsafe archive path.')
    return p


def normalize(data, output, repository_archive=False, *, require_build_script=True, source_dir=None,
              compile_script=None):
    if not data or len(data) > MAX_COMPRESSED:
        raise ValueError('Source archive is empty or exceeds 32 MiB compressed.')
    files = set()
    root = None
    total_size = 0
    subtree = safe_path(source_dir) if source_dir else None
    output = Path(output)
    tmp = output.with_suffix('.tmp')
    try:
        with (
            tarfile.open(fileobj=io.BytesIO(data), mode='r|gz') as incoming,
            tmp.open('wb') as packed,
            gzip.GzipFile(filename='', mode='wb', fileobj=packed, mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode='w|') as clean,
        ):
            for index, entry in enumerate(incoming):
                if index >= MAX_FILES:
                    raise ValueError('Too many archive entries.')
                total_size += entry.size
                if entry.size < 0 or total_size > MAX_SOURCE:
                    raise ValueError('Expanded archive exceeds 160 MiB.')
                if entry.name in ('.', './') and entry.isdir():
                    continue
                path = safe_path(entry.name)
                if repository_archive:
                    root = root or path.parts[0]
                    if path.parts[0] != root:
                        raise ValueError('Git archive must have one root directory.')
                    path = PurePosixPath(*path.parts[1:])
                if subtree:
                    if not path.is_relative_to(subtree):
                        continue
                    path = path.relative_to(subtree)
                if not path.parts or entry.isdir():
                    continue
                if (not entry.isfile() or '.git' in path.parts or path.as_posix() == 'executable'
                        or path.name in {'.env', 'id_rsa', 'id_ed25519'} or path.name.startswith('.env.')):
                    raise ValueError('Submit regular source files and a build script, without credentials or prebuilts.')
                name = path.as_posix()
                if compile_script is not None and name == 'compile.sh':
                    raise ValueError('An existing compile.sh must be preserved.')
                if name in files:
                    raise ValueError('Duplicate archive entry.')
                content = incoming.extractfile(entry).read()
                if content.startswith(b'\x7fELF'):
                    raise ValueError('The source archive includes a prebuilt ELF executable.')
                info = tarfile.TarInfo(name)
                info.mode = 0o755 if name == 'compile.sh' or entry.mode & 0o111 else 0o644
                info.size = len(content)
                clean.addfile(info, io.BytesIO(content))
                files.add(name)
            if compile_script is not None and files:
                info = tarfile.TarInfo('compile.sh')
                info.mode = 0o755
                info.size = len(compile_script)
                clean.addfile(info, io.BytesIO(compile_script))
                files.add(info.name)
        if require_build_script and ('compile.sh' not in files or len(files) < 2):
            raise ValueError('Archive needs a root compile.sh and source files.')
        if not files:
            raise ValueError('Archive contains no source files.')
        tmp.replace(output)
    except (tarfile.TarError, EOFError, gzip.BadGzipFile):
        raise ValueError('Source must be a readable gzip-compressed tar archive.') from None
    finally:
        tmp.unlink(missing_ok=True)
    return {'source_sha256': hashlib.sha256(data).hexdigest(), 'file_count': len(files)}
