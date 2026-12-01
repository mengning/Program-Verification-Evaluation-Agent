"""Resolve SDK tasks lazily and cache checksums from a fixed official snapshot."""
from functools import lru_cache
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / 'manifests/programbench.json').read_text())


def digest(path):
    with Path(path).open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


@lru_cache(maxsize=1)
def official_instances():
    try:
        from programbench.utils.load_data import load_all_instances
    except ImportError:
        raise ValueError('Install requirements.txt to use ProgramBench tasks.') from None
    if version('programbench') != LOCK['programbench_version']:
        raise ValueError('Install the pinned ProgramBench version in requirements.txt.')
    # SDK distributions may include example records without a complete source revision.
    return {item['instance_id']: item for item in load_all_instances()
            if re.fullmatch(r'[0-9a-f]{40}', item.get('commit', '')) and item.get('branches')}


def has_task(task_id):
    return task_id in official_instances()


def lookup(task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', task_id) or not has_task(task_id):
        raise ValueError('Unknown official task. Use /catalog to find the full instance ID.')
    instance = official_instances()[task_id]
    branches = {name: info for name, info in instance['branches'].items() if not info.get('ignored')}
    if not branches or any(not re.fullmatch(r'[0-9a-f]+', name) for name in branches):
        raise ValueError('Official task has no usable test branches.')
    ignored = {f"{branch}/{test['name']}" for branch, info in instance['branches'].items()
               for test in (info.get('ignored_tests') or [])}
    expected = {f'{branch}/{name}' for branch, info in branches.items() for name in info['tests']} - ignored
    if not expected:
        raise ValueError('Official task has no active tests.')
    entry = {'id': task_id, 'image': instance['image_name'], 'tests': len(expected), 'branches': list(branches)}
    return entry, instance, expected


def tasks():
    return {task_id: lookup(task_id)[0] for task_id in official_instances()}


def metadata_path(data_dir, task_id):
    return Path(data_dir) / 'metadata' / LOCK['programbench_version'] / LOCK['test_revision'] / (task_id + '.json')


def validate_metadata(record, entry):
    if (not isinstance(record, dict) or record.get('source') != LOCK or record.get('task') != entry
            or not isinstance(record.get('archives'), dict) or set(record['archives']) != set(entry['branches'])):
        raise ValueError('Cached task metadata differs from the pinned SDK or test snapshot. Run prepare again.')
    for archive in record['archives'].values():
        if not isinstance(archive, dict) or type(archive.get('size')) is not int or archive['size'] <= 0:
            raise ValueError('Invalid official archive metadata.')
        if set(archive) == {'size', 'sha256'}:
            value, length = archive['sha256'], 64
        elif set(archive) == {'size', 'git_blob_sha1'}:
            value, length = archive['git_blob_sha1'], 40
        else:
            raise ValueError('Missing official archive checksum.')
        if not isinstance(value, str) or not re.fullmatch(f'[0-9a-f]{{{length}}}', value):
            raise ValueError('Invalid official archive checksum.')
    return record


def task_metadata(data_dir, task_id, *, prepare=False, cache_only=False):
    entry, _, _ = lookup(task_id)
    path = metadata_path(data_dir, task_id)
    if path.is_file():
        try:
            return validate_metadata(json.loads(path.read_text()), entry)
        except (ValueError, TypeError):
            if not prepare or cache_only:
                raise ValueError('Invalid cached task metadata. Run online prepare again.') from None
    if not prepare or cache_only:
        raise ValueError(f'Missing task metadata for {task_id}. Run online prepare once, then retry offline.')

    from huggingface_hub import HfApi, RepoFile

    names = {f'{task_id}/tests/{branch}.tar.gz': branch for branch in entry['branches']}
    files = HfApi(token=False).get_paths_info(LOCK['test_repository'], list(names),
                    repo_type='dataset', revision=LOCK['test_revision'])
    archives = {}
    for file in files:
        if not isinstance(file, RepoFile) or file.path not in names:
            raise ValueError('Unexpected official archive metadata response.')
        checksum = {'sha256': file.lfs.sha256} if file.lfs else {'git_blob_sha1': file.blob_id}
        if file.lfs and file.lfs.size != file.size:
            raise ValueError('Official LFS archive size mismatch.')
        archives[names[file.path]] = {'size': file.size, **checksum}
    record = validate_metadata({'source': LOCK, 'task': entry, 'archives': archives}, entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / path.name
        temporary.write_text(json.dumps(record, indent=2) + '\n')
        temporary.replace(path)
    return record


def matches(path, expected):
    if not path.is_file() or path.stat().st_size != expected['size']:
        return False
    if 'sha256' in expected:
        return digest(path) == expected['sha256']
    # Non-LFS objects use Git's blob checksum, including its size-prefixed header.
    value = hashlib.sha1(f"blob {expected['size']}\0".encode())
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest() == expected['git_blob_sha1']


def test_blobs(data_dir, task_id):
    record = task_metadata(data_dir, task_id)
    path = Path(data_dir) / 'blobs' / task_id
    for branch, expected in record['archives'].items():
        if not matches(path / 'tests' / (branch + '.tar.gz'), expected):
            raise ValueError(f'Missing or invalid official test bundle {task_id}/{branch}. Run prepare first.')
    return path


def prepare_blobs(data_dir, task_id, cache_only=False):
    from huggingface_hub import hf_hub_download

    record = task_metadata(data_dir, task_id, prepare=True, cache_only=cache_only)
    folder = Path(data_dir) / 'blobs' / task_id / 'tests'
    folder.mkdir(parents=True, exist_ok=True)
    for branch, expected in record['archives'].items():
        target = folder / (branch + '.tar.gz')
        if matches(target, expected):
            continue
        source = Path(hf_hub_download(repo_id=LOCK['test_repository'], repo_type='dataset',
            revision=LOCK['test_revision'], filename=f'{task_id}/tests/{target.name}',
            local_files_only=cache_only, token=False))
        if not matches(source, expected):
            raise ValueError(f'Official download failed checksum: {task_id}/{branch}')
        with TemporaryDirectory(dir=folder) as staging:
            temporary = Path(staging) / target.name
            shutil.copyfile(source, temporary)
            if not matches(temporary, expected):
                raise ValueError(f'Official staged archive failed checksum: {task_id}/{branch}')
            temporary.replace(target)
    return test_blobs(data_dir, task_id)
