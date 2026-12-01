"""Run the published ProgramBench evaluator and retain its raw evidence."""
from collections import Counter
import gzip
import json
from pathlib import Path

from .catalog import LOCK, digest, lookup, metadata_path, test_blobs
from .docker_io import docker, evaluation_label, official_image, wheel_volume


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
                 'message': str((t.extra or {}).get('message', ''))[:500]} for t in filtered if t.status != 'passed']}


def evaluate(task, submission, data_dir, out, *, network='none', cpus=2, reference=None):
    from programbench import constants
    from programbench.eval.eval import Evaluator
    from programbench.utils.load_data import get_active_branches, get_ignored_branches, get_ignored_tests

    entry, instance, expected = lookup(task)
    blobs = test_blobs(data_dir, task)
    image, digests = official_image(task, data_dir)
    tag = 've-' + image.removeprefix('sha256:')[:24]
    docker('tag', image, entry['image'] + ':' + tag)
    if network not in {'none', 'bridge'}:
        raise ValueError('Official network must be none or bridge.')
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with wheel_volume(data_dir) as volume:
        args = ['--pull', 'never', '--network', network, '--memory', '4g', '--memory-swap', '4g',
                '--pids-limit', '512', '--cap-drop', 'SYS_PTRACE', '--label', evaluation_label(out)]
        if volume:
            args.extend(['--mount', f'type=volume,src={volume},dst=/opt/ve-wheels,readonly',
                         '-e', 'PIP_NO_INDEX=1', '-e', 'PIP_FIND_LINKS=/opt/ve-wheels'])
        original = constants.DOCKER_RUN_ARGS[:]
        constants.DOCKER_RUN_ARGS.extend(args)
        try:
            active = get_active_branches(instance)
            result = Evaluator(tests_branches=active,
                tests_by_branch={b: instance['branches'][b]['tests'] for b in active},
                ignored_tests=get_ignored_tests(instance), ignored_branches=get_ignored_branches(instance),
                image_name=entry['image'], image_tag=tag, solution_branch='submission',
                submission_archive=Path(submission).resolve(), blob_dir=blobs,
                remove_hashes=instance.get('eval_clean_hashes', []), instance_id=task,
                docker_cpus=cpus, branch_workers=1, branch_retries=1).run()
        finally:
            constants.DOCKER_RUN_ARGS[:] = original
    (out / 'evaluation.json.gz').write_bytes(gzip.compress(result.model_dump_json().encode(), mtime=0))
    junit = out / 'junit'
    junit.mkdir(exist_ok=True)
    for row in result.log:
        if row.get('step') == 'results_read' and row.get('returncode') == 0 and row.get('branch') in entry['branches']:
            (junit / (row['branch'] + '.xml.gz')).write_bytes(gzip.compress(row['output'].encode(), mtime=0))
    summary = record_score(result, instance, expected)
    provenance = {'task': task, 'programbench_version': LOCK['programbench_version'],
                  'test_revision': LOCK['test_revision'], 'test_metadata_sha256': digest(metadata_path(data_dir, task)),
                  'image_id': image, 'repo_digests': digests,
                  'source': reference or {}, 'built_executable_sha256': result.executable_hash,
                  'staged_submission_sha256': digest(submission), 'active_branches': active,
                  'network': network, 'offline_wheels': bool(volume), 'model_calls': 0}
    summary.update(provenance)
    headline = (f"{summary['passed']}/{summary['total']} 通过" if summary['status'] == 'scored'
                else f"评测不完整，已记录 {summary['observed']}/{summary['total']} 项")
    lines = ['# ProgramBench 官方评测', '', headline, '',
             f'- 任务 `{task}`', f'- 被测提交 `{provenance["source"].get("commit", "local archive")}`',
             f'- 官方版 `{LOCK["programbench_version"]}`，测试快照 `{LOCK["test_revision"]}`',
             f'- 镜像 `{image}`，网络 `{network}`，模型调用 0 次',
             f'- 原始记录 {summary["raw_records"]} 项，有效分支 {len(active)} 个',
             f'- 缺失 {len(summary["missing"])}，额外 {len(summary["extra"])}，重复 {len(summary["duplicates"])}',
             '', '完整断言与失败证据见 `summary.json`、`evaluation.json.gz` 和 `junit/`。', '']
    (out / 'report.md').write_text('\n'.join(lines))
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    return summary
