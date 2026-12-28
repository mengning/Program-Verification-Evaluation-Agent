"""Identify a pinned upstream import and a separately delivered CLI without running repository code."""
import hashlib
import io
import json
from pathlib import PurePosixPath
import re
import tarfile

from . import delivery, elf, task_reference
from .catalog import ROOT, lookup
from .source import MAX_CHECKOUT_COMPRESSED, MAX_CHECKOUT_FILES, MAX_CHECKOUT_SOURCE, safe_path

TREES = json.loads((ROOT / 'manifests/source-trees.json').read_text())
COMPAT = re.compile(r'行为兼容|兼容.{0,8}原程序|仿照|复刻|重新实现|重现.{0,10}行为|'
                    r'\b(?:programbench|reimplement(?:ation)?|behavior.compatible|drop.in replacement)\b', re.I)
SCRIPT = delivery.SCRIPT
ENTRY = re.compile(r'(?:bin/|scripts/)?([A-Za-z0-9_+.-]+)')


def fingerprint(data, *, original_hashes=None):
    """Hash the relative names, regular file contents and symlink targets, ignoring import time and archive prefix."""
    if not data or len(data) > MAX_CHECKOUT_COMPRESSED:
        raise ValueError('参考归档大小不符合要求。')
    files = {}
    root = None
    size = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode='r|gz') as archive:
        for index, row in enumerate(archive):
            size += row.size
            if index >= MAX_CHECKOUT_FILES or row.size < 0 or size > MAX_CHECKOUT_SOURCE:
                raise ValueError('参考源码超出容量限制。')
            path = safe_path(row.name)
            root = root or path.parts[0]
            if path.parts[0] != root:
                raise ValueError('参考归档存在多个根目录。')
            if row.isdir():
                continue
            key = path.relative_to(root).as_posix()
            if not (row.isfile() or row.issym()) or key in files or key == '.':
                raise ValueError('参考源码含链接、重复路径或无效文件。')
            if row.issym():
                # Compare link text only. Never follow a link in an untrusted archive.
                files[key] = 'link:' + row.linkname
            else:
                files[key] = hashlib.file_digest(archive.extractfile(row), 'sha256').hexdigest()
    if not files:
        raise ValueError('参考源码为空。')
    if original_hashes is not None:
        original_hashes.update(files.values())
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def identify(repo, base, *, original_hashes=None):
    matches = [task for task, record in TREES.items() if record['commit'] == base]
    if not matches:
        tree = fingerprint(repo.source_archive(base, with_reference=True), original_hashes=original_hashes)
        matches = [task for task, record in TREES.items() if record['sha256'] == tree]
    if len(matches) > 1:
        raise ValueError('参考源码匹配多个 ProgramBench 版本，请明确任务 ID。')
    if not matches:
        return None
    task = matches[0]
    if lookup(task)[1]['commit'] != TREES[task]['commit']:
        raise ValueError('参考源码索引与固定的 ProgramBench 版本不一致。')
    return task


def candidate_paths(changes):
    for name in changes:
        path = safe_path(name)
        if (set(path.parts[:-1]) & {'test', 'tests', 'docs', '__tests__'} or
                path.name.lower().startswith(('test_', 'readme.', 'license.')) or
                path.name.lower().endswith(('_test.py', '.md', '.rst'))):
            continue
        yield name


def select(repo, plan, info, request, *, llm=None):
    """Reconcile the task declaration and any verified import before choosing the entry point."""
    issue = info['issue'] or {}
    fields = task_reference.context(issue, info['title'], info['pr'], request)
    goal = '\n'.join(text for _, text in fields)
    official = task_reference.OFFICIAL.search(request)
    wants_compat = COMPAT.search(goal)
    requested = plan['task']
    if not (requested or official or wants_compat or plan['source_dir']
            or task_reference.INSTANCE.search(goal) or re.search('ProgramBench', goal, re.I)):
        return
    base = plan['pr_base']
    originals = set()
    matched = identify(repo, base, original_hashes=originals)
    if matched and requested and requested != matched:
        raise ValueError('任务 ID 与 PR 基线源码的上游版本不一致。')
    task, sources = task_reference.resolve(fields, TREES, requested=requested, matched=matched)
    if not task:
        if official or re.search('ProgramBench', goal, re.I):
            raise ValueError('无法确定 ProgramBench 任务，请在关联工单写明任务编号，或在本 PR 用 /evaluate <任务 ID> 指定。')
        return
    if not matched and not wants_compat and (not sources or (requested and sources == ['request'])):
        # Preserve existing /evaluate <id> deliveries, including prebuilt source archives.
        return
    if sources:
        lookup(task)
        plan['task_sources'] = sources
    changes = set(candidate_paths(info['changes']))
    directory = plan['source_dir']
    default_build = 'compile.sh' in changes
    if directory:
        local = {name[len(directory)+1:] for name in changes if name.startswith(directory + '/')}
        default_build = bool(local & delivery.PROJECT)
        if local and not default_build:
            default_build = bool(repo.file(directory + '/compile.sh', plan['commit'], optional=True))
        if not local and not llm:
            raise ValueError('当前 PR 没有改动候选目录，不能使用旧实现评测本次交付。')
        if local and not llm:
            default_build = True
    if not default_build:
        select_entry(repo, plan, info, request, task, changes, llm, originals)
    plan.update(task=task, task_commit=base, linked_issue=issue.get('number'))
    if matched:
        plan['upstream_commit'] = TREES[matched]['commit']


def select_entry(repo, plan, info, request, task, changes, llm, originals):
    program = task.split('__', 1)[1].rsplit('.', 1)[0].lower()
    entry = next(iter(changes)) if len(changes) == 1 else ''
    match = ENTRY.fullmatch(entry)
    mode = None
    if match and match[1].lower() in {program + ext for ext in ('', '.py', '.sh', '.js')}:
        data = repo.file(entry, plan['commit'], limit=elf.MAX_BINARY, optional=True)
        if data and repo.file(entry, plan['pr_base'], optional=True, limit=elf.MAX_BINARY) == data:
            raise ValueError('候选程序未变化，不能将参考程序计为本次交付。')
        if data and data.startswith(elf.MAGIC) and match[1].lower() == program:
            mode = 'elf'
        elif data and len(data) <= 2 * 1024 * 1024 and SCRIPT.match(data) and b'\x00' not in data:
            mode = 'script'
    if not mode:
        if not originals and llm:
            fingerprint(repo.source_archive(plan['pr_base'], with_reference=True), original_hashes=originals)
        entry, data = delivery.choose(repo, plan, info, request, task, changes, llm, originals)
        mode = plan['selection']['mode']
    if mode == 'elf':
        binary = elf.describe(entry, data)
        if binary['sha256'] in lookup(task)[1].get('eval_clean_hashes', []):
            raise ValueError('该程序在官方排除列表中，不能计分。')
        plan.update(binary=binary, source_dir=None)
    elif mode == 'script':
        plan.update(script={'path': entry, 'sha256': hashlib.sha256(data).hexdigest()}, source_dir=None)
