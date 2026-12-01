"""Prepare ProgramBench data, build a submission from Git, or score an existing archive."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from .catalog import LOCK, has_task, tasks
from .docker_io import official_image
from .official import evaluate
from .resources import prepare_official
from .repository import SHA
from .source import MAX_COMPRESSED, normalize
from .submission import TASK_MANIFEST, source_directory, stage_source, task_manifest, validate_submission


def pack_commit(task, repository, commit, directory, data_dir, out):
    if commit != 'HEAD' and not SHA.fullmatch(commit):
        raise ValueError('Use a complete commit SHA or HEAD.')

    def git(*args, check=True):
        return subprocess.run(['git', '-C', str(repository), *args], check=check,
                              capture_output=True, timeout=90).stdout

    ref = git('rev-parse', '--verify', commit + '^{commit}').decode().strip()
    if not SHA.fullmatch(ref):
        raise ValueError('Git did not return a complete commit SHA.')
    raw = git('show', f'{ref}:{TASK_MANIFEST}', check=False)
    settings = task_manifest(raw) if raw else {}
    if settings and settings['task_id'] != task:
        raise ValueError('Task ID does not match the committed repository manifest.')
    configured = directory if directory is not None else settings.get('solution_dir')
    source_dir = source_directory(configured, lambda: git('cat-file', '-t', ref + ':solution', check=False) == b'tree\n')
    data = git('archive', '--format=tar.gz', '--prefix=source/', ref)
    source = stage_source(data, out, source_dir=source_dir)
    return validate_submission(task, {**source, 'commit': ref}, data_dir, out)


def evaluate_archive(task, path, data_dir, out, network='none'):
    out.mkdir(parents=True, exist_ok=True)
    if path.stat().st_size > MAX_COMPRESSED:
        raise ValueError('Source archive exceeds 32 MiB.')
    clean = out / 'staged-submission.tar.gz'
    meta = normalize(path.read_bytes(), clean)
    return evaluate(task, clean, data_dir, out, network=network, reference=meta)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, default=Path(os.getenv('VE_DATA_DIR', '.data')))
    sub = parser.add_subparsers(dest='command', required=True)
    catalog = sub.add_parser('catalog')
    catalog.add_argument('filter', nargs='?', default='')
    prep = sub.add_parser('prepare')
    prep.add_argument('task', metavar='TASK')
    prep.add_argument('--cache-only', action='store_true')
    pack = sub.add_parser('pack')
    pack.add_argument('task', metavar='TASK')
    pack.add_argument('repository', type=Path)
    pack.add_argument('--commit', default='HEAD')
    pack.add_argument('--source-dir')
    pack.add_argument('--out', type=Path, required=True)
    grade = sub.add_parser('evaluate')
    grade.add_argument('task', metavar='TASK')
    grade.add_argument('archive', type=Path)
    grade.add_argument('out', type=Path)
    grade.add_argument('--network', default='none', choices=['none', 'bridge'])
    args = parser.parse_args()
    if args.command == 'catalog':
        catalog = tasks()
        selected = [v for k, v in catalog.items() if args.filter.lower() in k.lower()]
        print(json.dumps({'snapshot': LOCK['test_revision'], 'catalog_size': len(catalog), 'matches': [
            {'id': row['id'], 'official_tests': row['tests'], 'branches': len(row['branches'])} for row in selected]}, indent=2))
        return 0
    if not has_task(args.task):
        parser.error('Unknown task. Use catalog to find a full ProgramBench task ID.')
    if args.command == 'prepare':
        prepare_official(args.task, args.data, cache_only=args.cache_only)
        image, digests = official_image(args.task, args.data)
        directory = args.data / 'blobs' / args.task
        print(json.dumps({'task': args.task, 'blobs': str(directory), 'image': image, 'digests': digests}))
        return 0
    if args.command in ('pack', 'evaluate'):
        prepare_official(args.task, args.data)
    if args.command == 'pack':
        summary = pack_commit(args.task, args.repository, args.commit, args.source_dir, args.data, args.out)
        print(json.dumps({'status': summary['status'], 'submission': str(args.out / 'submission.tar.gz'),
                          'sha256': summary['submission_sha256']}))
        return 0 if summary['status'] == 'packed' else 2
    summary = evaluate_archive(args.task, args.archive, args.data, args.out, args.network)
    print(json.dumps({key: summary[key] for key in ('status', 'task', 'passed', 'total')}, ensure_ascii=False))
    return 0 if summary['status'] == 'scored' else 2


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
