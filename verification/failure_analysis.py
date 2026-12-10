"""Derive a repair handoff from observed ProgramBench assertions."""
import base64
from collections import Counter, defaultdict
import html
import json
import re
from zipfile import ZIP_DEFLATED, ZipFile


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


def make_analysis(summary, repository, issue, commit):
    cases = []
    for row in summary.get('failed_tests', []):
        case = {'id': row['id'], 'status': row['status'], 'message': evidence(row.get('message'), 1800)}
        case['group'] = row.get('group') or group_for(case)
        cases.append(case)
    for case_id in summary.get('missing', []):
        cases.append({'id': case_id, 'status': 'not_run', 'group': 'infrastructure', 'message': '官方结果缺少此条记录。'})
    counts = Counter(case['group'] for case in cases)
    groups = [{'id': key, 'label': GROUPS[key][0], 'count': count, 'check': GROUPS[key][1]}
              for key, count in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    if 'suite_id' in summary:
        provenance = {'schema': 'generated-cli-failure-analysis/v1', 'suite_id': summary['suite_id']}
    else:
        provenance = {'schema': SCHEMA, 'task': summary['task'], 'test_revision': summary['test_revision']}
    return {**provenance, 'repository': repository, 'issue': issue, 'candidate_commit': commit,
            'status': summary['status'], 'passed': summary['passed'], 'total': summary['total'],
            'groups': groups, 'failed_tests': cases,
            'evaluation_errors': {'missing': len(summary.get('missing', [])), 'duplicate': len(summary.get('duplicates', [])),
                                  'extra': len(summary.get('extra', [])), 'branch_errors': len(summary.get('branch_errors', {})),
                                  'warnings': len(summary.get('warnings', [])), 'error_code': summary.get('error_code')}}


def write_analysis(out, analysis):
    branches = []
    if analysis['schema'] == SCHEMA:
        failed_branches = {
            case['id'].partition('/')[0] for case in analysis['failed_tests'] if case['status'] != 'not_run'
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
    if analysis['status'] == 'scored' and not analysis['failed_tests']:
        return

    suite = (f"生成套件 `{analysis['suite_id']}`" if 'suite_id' in analysis
             else f"ProgramBench 测试快照 `{analysis['test_revision']}`")
    report = ['# 未通过用例分析', '',
              f"基于候选 `{analysis['candidate_commit']}` 和{suite}。",
              f"观察到 {analysis['passed']}/{analysis['total']} 项通过。", '']
    if analysis['status'] != 'scored':
        report.extend(['本轮评测不完整。先检查评测环境和缺失分支，再判断候选行为。', ''])
    for group in analysis['groups']:
        report.extend([f"## {group['label']}（{group['count']}）", '', group['check'], ''])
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
    payload = json.dumps(transfer, ensure_ascii=False, separators=(',', ':')).encode()
    while len(payload) > 24576 and samples:
        samples.pop()
        payload = json.dumps(transfer, ensure_ascii=False, separators=(',', ':')).encode()
    encoded = base64.b64encode(payload).decode()
    lines = []
    if analysis['status'] != 'scored':
        lines.extend(['### 评测不完整', '', '先复查评测环境与未执行的分支。此结果不作为源码修复依据。', ''])
    elif analysis['failed_tests']:
        lines.extend(['### 未通过用例分析', ''])
    for group in analysis['groups']:
        representative = by_group[group['id']][0]
        case_id = html.escape(representative['id']).replace('`', "'")
        lines.append(f"- **{group['label']}（{group['count']} 项）** {group['check']} 例 `{case_id}`。")
        if representative['message']:
            example = ' '.join(representative['message'].split())
            lines.append('  > ' + html.escape(evidence(example, 230)))
    if lines:
        lines.extend(['', '逐条证据保存在 `failure-analysis.md` 和 `failure-analysis.json`。', ''])
        if analysis.get('junit_attachment'):
            lines.extend(['附件的 `junit/` 保留有失败记录的分支原始 JUnit。', ''])
        if analysis.get('run_logs'):
            lines.extend(['本轮可取得的构建和运行日志在附件的 `logs/` 中。', ''])
    lines.append(f'<!-- {MARKER} {encoded} -->')
    return '\n'.join(lines)
