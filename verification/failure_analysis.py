"""Derive a repair handoff from observed ProgramBench assertions."""
import base64
from collections import Counter, defaultdict
import hashlib
import html
import io
import json
import re
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile


SCHEMA = 'programbench-failure-analysis/v1'
MARKER = 'evaluate-feedback/v1'
GROUPS = {
    'infrastructure': ('评测或运行环境', '先复核构建、测试分支和执行错误。'),
    'arguments': ('参数、帮助与版本', '用对应参数复现，检查选项解析、默认值、退出码及诊断通道。'),
    'exit': ('退出状态或超时', '用最小输入复现，检查正常和异常退出条件。'),
    'files': ('文件和目录行为', '检查路径解析、文件内容、输出位置和错误处理。'),
    'stderr': ('错误提示', '检查 stderr 文本、顺序、换行和对应退出状态。'),
    'output': ('输出内容或格式', '比较输出字节、换行、空白和顺序，再检查产生差异的输入路径。'),
    'other': ('其他断言差异', '依据断言证据复现同类输入，确认差异原因后修改。'),
}
CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


def evidence(value, limit):
    value = CONTROL.sub(lambda match: f'\\x{ord(match[0]):02x}', str(value or '')).strip()
    return value if len(value) <= limit else value[:limit] + ' …'


def group_for(row):
    if row['status'] != 'failure':
        return 'infrastructure'
    name = row['id'].rsplit('/', 1)[-1].lower()
    msg = row['message'].lower()
    if re.search(r'\b(?:arg(?:s|ument)?s?|options?|flags?|help|version|usage)\b', name.replace('_', ' ')):
        return 'arguments'
    if re.search(r'\b(?:returncode\s*[!=]=|exit\s*code|time(?:d)?\s*out|timeout)', msg) and not (
            '.stdout' in msg or '.stderr' in msg):
        return 'exit'
    if re.search(r'\b(?:path|file|directory|mkdir|rename)\b', name.replace('_', ' ')):
        return 'files'
    if '.stderr' in msg or re.search(r'\b(?:stderr|diagnostic)\b', name.replace('_', ' ')):
        return 'stderr'
    if '.stdout' in msg or re.search(r'\b(?:stdout|output|format|render)\b', name.replace('_', ' ')) or 'assert ' in msg:
        return 'output'
    return 'other'


def observation(field, value):
    if field in ('stdout', 'stderr') and isinstance(value, str):
        raw = base64.b64decode(value)
        tail = f'（共 {len(raw)} 字节）' if len(raw) > 160 else ''
        return repr(raw[:160]) + tail
    return evidence(json.dumps(value, ensure_ascii=False), 280)


def replay_failures(summary, suite):
    by_id = {item['id']: item for item in suite['cases']}
    groups = {'exit': 'exit', 'files': 'files', 'stderr': 'stderr', 'stdout': 'output'}
    for row in summary['cases']:
        if row['status'] == 'passed':
            continue
        item = by_id[row['id']]
        case = item['input']
        actual, expected = row['actual'], item['expected']
        lines = [f"{row['name']}（{row['category']}）"]
        invocations = case.get('steps', [case])
        arguments = json.dumps([step['argv'] for step in invocations], ensure_ascii=False)
        lines.append('命令参数 ' + evidence(arguments, 280))
        if 'error' in actual:
            lines.append(f"执行错误 {actual['error']}。")
            yield {'id': row['id'], 'status': 'system_error', 'message': '\n'.join(lines)}
            continue
        fields = set()
        steps = zip(expected.get('steps', [expected]), actual.get('steps', [actual]), strict=True)
        for number, (want, got) in enumerate(steps, 1):
            for field, value in want.items():
                if got.get(field) != value:
                    fields.add(field)
                    before = observation(field, value)
                    after = observation(field, got.get(field))
                    lines.append(f'第 {number} 步 {field} 期望 {before}，实际 {after}。')
        group = next((label for field, label in groups.items() if field in fields), 'other')
        yield {'id': row['id'], 'status': 'failure', 'message': '\n'.join(lines), 'group': group}


def incomplete_reason(summary):
    reasons = {'compile_failed': '官方构建命令执行失败，测试尚未开始。',
               'stage_direct_elf_failed': '无法在评测环境中核验或载入 PR 中的 ELF，测试尚未开始。',
               'evaluation_worker_failed': '评测进程异常退出，未生成完整结果。',
               'evaluation_worker_timeout': '评测进程运行超过两小时，已停止。'}
    code = summary.get('error_code')
    if code in reasons:
        return reasons[code]
    if summary.get('reason'):
        return summary['reason']
    if code:
        return '官方评测返回错误 ' + inline(code, 100) + '。'
    counts = [f'{label} {len(summary[key])} 项' for key, label in
              [('branch_errors', '分支执行错误'), ('missing', '缺失结果'), ('duplicates', '重复记录'),
               ('extra', '额外记录'), ('warnings', '评测警告')] if summary.get(key)]
    counts += [f'{label} {summary["states"][key]} 项' for key, label in
               [('system_error', '运行异常'), ('not_run', '未执行')] if summary.get('states', {}).get(key)]
    return '，'.join(counts) + '。' if counts else '评测器未返回完整成绩或具体错误。'


def make_analysis(summary, repository, issue, commit):
    cases = []
    for row in summary.get('failed_tests', []):
        if row['status'] == 'not_run':
            continue
        case = {'id': row['id'], 'status': row['status'], 'message': evidence(row.get('message'), 1800)}
        case['group'] = row.get('group') or group_for(case)
        cases.append(case)
    counts = Counter(case['group'] for case in cases)
    groups = [{'id': key, 'label': GROUPS[key][0], 'count': count, 'check': GROUPS[key][1]}
              for key, count in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    if 'suite_id' in summary:
        provenance = {'schema': 'generated-cli-failure-analysis/v1', 'suite_id': summary['suite_id']}
    else:
        provenance = {'schema': SCHEMA, 'task': summary['task'], 'test_revision': summary['test_revision']}
        source = summary.get('source') or {}
        if source:
            provenance.update(build_recipe=source.get('build_recipe'), upstream_commit=source.get('upstream_commit'),
                              linked_issue=source.get('linked_issue'),
                              executable_sha256=summary.get('built_executable_sha256'),
                              submission_sha256=summary.get('staged_submission_sha256'))
            for key in ('script', 'binary', 'selection', 'task_sources'):
                if source.get(key):
                    provenance[key] = source[key]
            for key in ('image_id', 'repo_digests', 'test_metadata_sha256', 'programbench_version',
                        'active_branches', 'observed', 'states', 'ignored_records', 'network', 'executable_checks',
                        'model_calls'):
                if key in summary:
                    provenance[key] = summary[key]
    if summary['status'] != 'scored':
        provenance['reason'] = incomplete_reason(summary)
        if summary.get('compiler'):
            provenance['compiler'] = summary['compiler']
    return {**provenance, 'repository': repository, 'issue': issue, 'candidate_commit': commit,
            'status': summary['status'], 'passed': summary['passed'], 'total': summary['total'],
            'groups': groups, 'failed_tests': cases,
            'evaluation_errors': {'missing': len(summary.get('missing', [])), 'duplicate': len(summary.get('duplicates', [])),
                                  'extra': len(summary.get('extra', [])), 'branch_errors': len(summary.get('branch_errors', {})),
                                  'warnings': len(summary.get('warnings', [])), 'error_code': summary.get('error_code')}}


PREVIEW_LIMIT = 4
DIAGNOSIS_CATEGORIES = ('实现缺陷', '环境问题', '前提冲突', '证据不足')
DIAGNOSIS_PREFIX = re.compile(r'^(?:' + '|'.join(DIAGNOSIS_CATEGORIES) + r')\s*[·:：]\s*')


def diagnosis_lines(analysis, *, preview=False):
    info = analysis.get('diagnosis') or {}
    if not info:
        return []
    if info['status'] != 'ready':
        stage = info['attempts'][-1]['stage'] if info.get('attempts') else None
        reason = {'request': '模型请求失败', 'parse': '模型返回内容解析失败',
                  'validate': '模型返回内容未通过校验'}.get(stage, '模型分析不可用')
        if info['status'] == 'unconfigured':
            reason = '未配置仓库模型'
        return [f'{reason}，本轮未生成 AI 诊断。', '']
    findings = info['findings']
    lines = ['### AI 诊断与修复建议', '']
    if 'stopped_batch' in info:
        lines += [f"第 {info['stopped_batch']} 批诊断未完成，仅展示已获得的建议。", '']
    elif info.get('groups_sent', 0) < info.get('group_count', 0):
        lines += [f"受诊断上限影响，本轮仅提交了 {info['groups_sent']} 组样本。", '']
    cited = {n for item in findings for n in item.get('group_numbers', [])}
    missed = [g for n, g in enumerate(info.get('groups', []), 1) if n not in cited and len(g) >= 5]
    if missed:
        examples = '、'.join(inline(g[0].partition('[')[0].split('.')[-1], 55) + f'（{len(g)} 项）'
                            for g in missed[:3])
        lines += [f'还有 {len(missed)} 组高频现象未获具体建议，包括 {examples}。', '']
    visible = findings[:PREVIEW_LIMIT] if preview else findings
    for i, item in enumerate(visible, 1):
        ids = item['case_ids']
        example = ids[0].rsplit('.', 1)[-1]
        label = inline(example, 75) + (f' 等 {len(ids)} 项' if len(ids) > 1 else '')
        if item.get('similar_count', 0) > len(ids):
            label += f"（相似现象共 {item['similar_count']} 项）"
        if not preview and item.get('category') in DIAGNOSIS_CATEGORIES:
            label = item['category'] + ' · ' + label
        lines.extend([f'**{i}.** {label}', ''])
        for key, title in (('observation', '现象'), ('cause', '可能原因'), ('fix', '修复建议'), ('verify', '验证方法')):
            # Model text is untrusted. Do not turn it into links, markup or mentions.
            value = DIAGNOSIS_PREFIX.sub('', item[key]) if preview else item[key]
            text = re.sub(r'([\\*_\[\]\x60])', r'\\\1', html.escape(value, quote=False))
            lines.append(f'- **{title}**　{text}')
        lines.append('')
    return lines


def write_analysis(out, analysis):
    branches = []
    if analysis['schema'] == SCHEMA:
        failed_branches = {
            case['id'].partition('/')[0] for case in analysis['failed_tests']
        }
        branches = [branch for branch in sorted(failed_branches)
                    if re.fullmatch(r'[0-9a-f]{12,40}', branch) and (out / 'junit' / (branch + '.xml.gz')).is_file()]
        if branches:
            analysis = {**analysis, 'junit_branches': branches}
    logs = [name for name in ('console.log', 'build.log', 'evaluation.json.gz')
            if analysis['status'] != 'scored' and (out / name).is_file() and (out / name).stat().st_size]
    if logs:
        analysis = {**analysis, 'run_logs': logs}
    path = out / 'failure-analysis.json'
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(analysis, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)
    if not analysis['failed_tests'] and not logs:
        return analysis

    suite = (f"生成套件 `{analysis['suite_id']}`" if 'suite_id' in analysis
             else f"ProgramBench 测试快照 `{analysis['test_revision']}`")
    report = ['# 未通过用例分析', '',
              f"基于候选 `{analysis['candidate_commit']}` 和{suite}。",
              analysis.get('reason') or f"观察到 {analysis['passed']}/{analysis['total']} 项通过。", '']
    if analysis.get('binary'):
        report += ['本轮使用官方用例直接测试已交付的 ELF，未验证源码构建。', '']
    report.extend(diagnosis_lines(analysis))
    if advice := analysis.get('recovery', {}).get('advice'):
        report.extend([advice, ''])
    for group in analysis['groups']:
        report.extend([f"## {group['label']}（{group['count']}）", ''])
        if not analysis.get('diagnosis', {}).get('findings'):
            report.extend([group['check'], ''])
        for case in analysis['failed_tests']:
            if case['group'] != group['id']:
                continue
            report.append(f"- {html.escape(case['id'])}（{html.escape(case['status'])}）")
            if case['message']:
                report.extend('  > ' + html.escape(line) for line in case['message'].splitlines())
        report.append('')
    markdown = out / 'failure-analysis.md'
    markdown.write_text('\n'.join(report) + '\n')
    target = out / 'failure-analysis.zip'
    pending = out / 'failure-analysis.zip.tmp'
    with ZipFile(pending, 'w', compression=ZIP_DEFLATED) as attachment:
        attachment.write(markdown, markdown.name)
        attachment.write(path, path.name)
        for branch in branches:
            name = 'junit/' + branch + '.xml.gz'
            attachment.write(out / name, name)
        for name in logs:
            attachment.write(out / name, 'logs/' + name)
    pending.replace(target)
    return analysis


def issue_feedback(analysis):
    by_group = defaultdict(list)
    for case in analysis['failed_tests']:
        by_group[case['group']].append(case)
    samples = []
    for index in range(6):
        for group in analysis['groups']:
            cases = by_group[group['id']]
            if index < len(cases):
                sample = {**cases[index], 'message': evidence(cases[index]['message'], 650)}
                samples.append(sample)
            if len(samples) == 26:
                break
        if len(samples) == 26:
            break
    transfer = {**analysis, 'failed_tests': samples, 'failure_count': len(analysis['failed_tests'])}
    if 'diagnosis' in transfer:
        # The full findings and case IDs are in the attachment. Keep the marker bounded.
        transfer['diagnosis'] = {k: v for k, v in transfer['diagnosis'].items() if k not in ('findings', 'groups')}
    payload = json.dumps(transfer, ensure_ascii=False, separators=(',', ':')).encode()
    while len(payload) > 24576 and samples:
        samples.pop()
        payload = json.dumps(transfer, ensure_ascii=False, separators=(',', ':')).encode()
    encoded = base64.b64encode(payload).decode()
    marker = f'<!-- {MARKER} {encoded} -->'
    if analysis['schema'] == SCHEMA or not samples:
        return marker
    lines = ['### 未通过用例分析', '']
    for group in analysis['groups']:
        case = by_group[group['id']][0]
        lines.append(f"- **{group['label']}（{group['count']} 项）** {inline(case['id'], 80)} "
                     f"{inline(case['message'], 230)}")
    return '\n'.join([*lines, '', '逐条证据见附件 `failure-analysis.zip`。', '', marker])


def previous_failures(repo, current, username, before):
    """Use the last scored PR revision, never extrapolate from the marker's samples."""
    if not username or not before:
        return
    number = current['issue']
    try:
        previous = None
        for page in range(1, 101):
            rows = repo.api(f'/issues/{number}/comments?limit=50&page={page}')
            for row in rows:
                if row['id'] >= before or (row.get('user') or {}).get('login') != username:
                    continue
                match = re.search(r'^<!-- evaluate-feedback/v1 ([A-Za-z0-9+/=]{1,32768}) -->$', row['body'], re.M)
                if not match:
                    continue
                item = json.loads(base64.b64decode(match[1], validate=True))
                if (item['status'] == 'scored' and item['candidate_commit'] != current['candidate_commit']
                        and bool(item.get('binary')) == bool(current.get('binary'))
                        and all(item[k] == current[k] for k in ('schema', 'repository', 'issue', 'task', 'test_revision', 'total'))
                        and (not previous or row['id'] > previous[0])):
                    previous = row['id'], item
            if len(rows) < 50:
                break
        if not previous:
            return
        comment, item = previous
        for page in range(1, 101):
            commits = repo.api(f'/pulls/{number}/commits?limit=20&page={page}')
            if any(c['sha'] == item['candidate_commit'] for c in commits):
                break
            if len(commits) < 20:
                return
        else:
            return
        if item['passed'] == item['total'] and item['failure_count'] == 0:
            return set()
        limit = 16 << 20
        raw = repo.evidence(comment, limit, 'failure-analysis.zip')
        expected = item.get('attachment_sha256') or item['junit_attachment']['sha256']
        if hashlib.sha256(raw).hexdigest() != expected:
            return
        with ZipFile(io.BytesIO(raw)) as archive:
            if archive.getinfo('failure-analysis.json').file_size > limit:
                return
            old = json.loads(archive.read('failure-analysis.json'))
        if any(old[k] != item[k] for k in ('repository', 'issue', 'candidate_commit', 'task', 'test_revision',
                                          'schema', 'status', 'total', 'passed')):
            return
        ids = {case['id'] for case in old['failed_tests']}
        if len(ids) == len(old['failed_tests']) == item['failure_count'] == item['total'] - item['passed']:
            return ids
    except (OSError, ValueError, KeyError, TypeError, BadZipFile, RuntimeError):
        return  # An unavailable comparison must never prevent publication of this score.


def inline(value, limit):
    text = evidence(' '.join(str(value).split()), limit)
    return '`' + text.replace('`', "'").replace('|', '｜').replace('@', '＠') + '`'


def incomplete_stage(code):
    return {'compile_failed': '编译候选源码', 'stage_direct_elf_failed': '核验并载入候选 ELF',
            'snapshot_unavailable': '准备官方测试快照', 'candidate_mismatch': '核对被测程序',
            'executor_unavailable': '准备隔离环境'}.get(code, '执行官方评测')


def official_comment(analysis, version, pull, prior=None):
    total, passed = analysis['total'], analysis['passed']
    program = analysis['task'].split('__')[-1].rsplit('.', 1)[0]
    scored = analysis['status'] == 'scored'
    build = analysis['evaluation_errors']['error_code'] == 'compile_failed'
    if scored:
        title = '✅ 官方评测全部通过' if passed == total else '⚠️ 官方评测未通过'
        result = f'{passed}/{total} 通过（{passed/total:.1%}）'
    else:
        title = '❌ 官方构建失败' if build else '⏸️ 评测未完成'
        code = analysis['evaluation_errors']['error_code']
        if build or code in ('snapshot_unavailable', 'executor_unavailable', 'stage_direct_elf_failed'):
            result = '未执行测试 · 本轮未计分'
        else:
            result = '未能确认完整测试结果 · 本轮未计分'
    sha = analysis['candidate_commit']
    commit = f'[提交 `{sha[:8]}`](/{analysis["repository"]}/commit/{sha})'
    lines = [f'## {title}', '', f'**{program} · {result}**', '',
             (f'被测 PR #{pull} · ' if pull else '') + commit +
             f' · ProgramBench {version} · 快照 `{analysis["test_revision"][:8]}`']
    cases = analysis['failed_tests']
    if choice := analysis.get('selection'):
        labels = {'elf': '可执行文件', 'script': '独立脚本', 'interpreted': '脚本源码', 'compile': '单文件源码',
                  'builder': '构建脚本', 'builder-output': '构建脚本', 'project': '项目构建入口'}
        lines += ['', f"AI 识别的{labels[choice['mode']]}　{inline(choice['path'], 300)}"]
    if analysis.get('binary'):
        lines += ['', '**ELF 直接评测** · 使用官方用例，未验证源码构建。']
    if scored and prior is not None:
        failed = {case['id'] for case in cases}
        if len(failed) == len(cases) == total - passed:
            lines += ['', f'上轮通过 {total-len(prior)} 项，本轮修复 **{len(prior-failed)}** 项，'
                      f'新增失败 **{len(failed-prior)}** 项。']
    if scored and passed == total:
        return '\n'.join(lines)
    if scored:
        lines += ['', f'### 未通过用例分析（{total-passed} 项）', '',
                  '| 分类 | 数量 | 代表用例 |', '|---|---:|---|']
        for group in analysis['groups']:
            case = next(c for c in cases if c['group'] == group['id'])
            name = inline(case['id'].partition('[')[0].split('/')[-1].split('.')[-1], 58)
            lines.append(f"| {group['label']} | {group['count']} | {name} |")
        extra = len((analysis.get('diagnosis') or {}).get('findings', [])) - PREVIEW_LIMIT
        footer = (f'另有 {extra} 条诊断建议，与完整用例和断言一并收录在附件 `failure-analysis.zip`。'
                  if extra > 0 else '完整用例和断言见附件 `failure-analysis.zip`。')
        lines += ['', *diagnosis_lines(analysis, preview=True), footer]
    else:
        stage = incomplete_stage(code)
        lines += ['', '**中止阶段**　' + stage, '', '**未完成原因**　' + analysis['reason']]
        if analysis.get('compiler'):
            lines += ['', '编译器输出节选　' + inline(analysis['compiler'], 360)]
        if advice := analysis.get('recovery', {}).get('advice'):
            lines += ['', advice]
        elif code == 'snapshot_unavailable' and '429' in analysis['reason']:
            lines += ['', '下载服务正在限流。请等限流解除后重试，无需修改候选程序。']
    return '\n'.join(lines)
