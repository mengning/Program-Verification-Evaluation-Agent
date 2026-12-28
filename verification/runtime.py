"""Serve one final DevStar Issue reply per event and deliver evidence before releasing scratch."""
from contextvars import ContextVar
import tempfile
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from . import diagnosis, evidence, executor, project
from .scope import bind, check_repositories, ready, requested_scope
from .catalog import SnapshotUnavailable, LOCK, ROOT, digest, lookup, tasks
from .devstar import DevStarEvents, RUNTIME_PROTOCOL, TASK_CONTRACT
from .failure_analysis import (incomplete_stage, issue_feedback, make_analysis, official_comment, previous_failures,
                               replay_failures, write_analysis)
from .issue import issue_command, native_task, pull_request_number, resolve_plan
from .network import online_enabled
from .repository import Repository, SHA
from .repository_generation import build_command, generate_repository
from .sandbox import build_candidate
from .resources import prepare_official
from .lifecycle import Resources, janitor
from . import elf
from .submission import SUBMISSION, stage_repository, validate_submission
from .suites import REPOSITORY_RUNNER, canonical, read_suite, replay

RUNTIME = DevStarEvents()
MANIFEST = json.loads((ROOT / '.devstar/agent.json').read_text())
ACTIVE = {}
NATIVE_MESSAGE_BYTES = 8192


def data_directory():
    return Path(os.getenv('VE_DATA_DIR', '/opt/verification-data')).resolve()


_event_root = ContextVar('event_root', default=None)


def state_directory():
    if root := _event_root.get():
        return root
    return Path(os.getenv('VE_STATE_DIR', str(ROOT / '.state'))).resolve()


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_bytes(canonical(value) + b'\n')
    temporary.replace(path)


def event_body(event):
    body = event.get('body') or {}
    if isinstance(body, str):
        body = json.loads(body)
    if not isinstance(body, dict):
        raise ValueError('DevStar 事件详情格式无效。')
    return body


def context(event, body):
    if event.get('event') not in (None, 'agent_command'):
        raise ValueError('此 Agent 仅处理 DevStar 委托任务。')
    task_source = (body.get('task') or {}).get('source') or {}
    issue = body.get('issue') or task_source.get('issue') or {}
    pull = pull_request_number(body)
    if pull is None and (body.get('pull_request') is not None or issue.get('pull_request') is not None
                         or task_source.get('type') == 'pull_request'):
        raise ValueError('DevStar 未将此请求绑定到有效的 PR 评论。')
    source = body.get('source')
    issue_number = pull or issue.get('number') or body.get('issue_number')
    if not issue_number and isinstance(source, dict):
        issue_number = source.get('issue_number')
    number = int(issue_number or 0)
    if number <= 0:
        raise ValueError('DevStar 未提供有效的 Issue 编号。')

    scope = check_repositories(event, body)
    repositories = (body.get('repository') or {}, event.get('repository') or {})
    repo = {**repositories[0], **repositories[1]}
    owner = repo.get('owner')
    if isinstance(owner, dict):
        owner = owner.get('login') or owner.get('username') or owner.get('name')
    name = repo.get('full_name') or f"{owner or ''}/{repo.get('name') or ''}"
    account = (event.get('credentials') or {}).get('service_account') or {}
    if not isinstance(account.get('token'), str) or not account['token']:
        raise ValueError('DevStar 未提供仓库服务账号凭据。')
    return Repository(RUNTIME.platform_url(), name, account['token']), scope, number, account.get('username')


def event_directory(scope, issue, event_id):
    if event_id <= 0:
        raise ValueError('DevStar 未提供有效的事件编号。')
    return state_directory() / 'repositories' / str(scope) / f'issue-{issue}' / f'run-{event_id}'


def load_suite(directory, repository):
    suite = read_suite((directory / 'suite.json').read_bytes())
    spec = json.loads((directory / 'evaluation-spec.json').read_text())
    reference = suite['reference']
    image = reference.get('image_id')
    if (reference.get('repository') != repository.name or spec.get('profile') != REPOSITORY_RUNNER
            or spec.get('source', {}).get('repository') != repository.name
            or spec.get('source', {}).get('commit') != reference.get('commit')
            or not isinstance(image, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image)
            or spec.get('image_id') != image
            or hashlib.sha256(canonical(spec)).hexdigest() != reference.get('spec_sha256')):
        raise ValueError('测试套件与此仓库、参考源码或评测规格不匹配。')
    return suite, spec


def generate(repository, plan, out, llm):
    prior = None
    if previous := plan.get('prior'):
        directory = out.parent / previous
        suite, spec = load_suite(directory, repository)
        summary = json.loads((directory / 'summary.json').read_text())
        if summary['suite_id'] != suite['suite_id'] or spec['source']['commit'] != plan['commit']:
            raise ValueError('历史套件与本次锁定的参考提交不一致。')
        prior = {'commit': previous, 'suite': suite, 'rounds': summary['total_rounds']}
    archive = out / 'reference-source.tar.gz'
    reference = repository.prepare_source(plan['commit'], archive, source_dir=plan['source_dir'])
    return generate_repository(archive, reference, out, llm, lambda phase: ACTIVE.update(phase=phase),
                               prior=prior, rounds=plan['rounds'])


def replay_generated(repository, plan, out):
    suite, spec = load_suite(out.parent / plan['prior'], repository)
    source = out / 'candidate-source.tar.gz'
    candidate = repository.prepare_source(plan['commit'], source, source_dir=plan['source_dir'])
    candidate['suite_run'] = plan['prior']
    with build_candidate(spec['image_id'], source, out, build_script=build_command(spec['build'])) as (image, executable):
        return replay(suite, image, executable, out, candidate)


def evaluate_official(repository, plan, out, resources, data, pin):
    ACTIVE['phase'] = 'pack'
    source = stage_repository(repository, plan, out, reuse_archive=True)
    source['task_commit'] = plan['task_commit']
    for key in ('upstream_commit', 'linked_issue', 'task_sources'):
        if plan.get(key):
            source[key] = plan[key]
    from .portable_image import PortableResources
    save(out / 'job.json', {'executor': 'uml' if isinstance(resources, PortableResources) else 'docker', 'task': plan['task'], 'source': source,
                             'archive': str(out / (elf.ARCHIVE if source.get('binary') else SUBMISSION)), 'data': str(data),
                             'task_image': pin, 'owner': resources.owner, 'sdk_tag': resources.sdk_tag()})
    # Only the controller holds the service credentials. The SDK worker receives paths and pinned metadata.
    allowed = ('PATH', 'LANG', 'LC_ALL', 'VE_REPO_IMAGE', 'VE_EGRESS_PROFILE', 'VE_NETWORK_MODE',
               'VE_NETWORK_MTU', 'DOCKER_HOST', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH',
               'VE_UPSTREAM_PROXY', 'https_proxy', 'HTTPS_PROXY', 'PB_DOH_ENDPOINT', 'PB_DOH_JSON_ENDPOINT')
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    env.update(HOME='/tmp', DOCKER_CONFIG=str(out / 'empty-docker-config'))
    ACTIVE['phase'] = 'official_evaluation'
    error = None
    try:
        with (out / 'console.log').open('wb') as log:
            completed = subprocess.run([sys.executable, '-m', 'verification.worker', str(out)], cwd=ROOT,
                                       env=env, stdout=log, stderr=subprocess.STDOUT, timeout=7200)
        if completed.returncode:
            error = 'evaluation_worker_failed'
    except subprocess.TimeoutExpired:
        error = 'evaluation_worker_timeout'
    if error and not (out / 'summary.json').is_file():
        _, _, expected = lookup(plan['task'])
        summary = {'kind': 'programbench_evaluation', 'status': 'incomplete', 'fully_resolved': False,
                   'task': plan['task'], 'source': source, 'programbench_version': LOCK['programbench_version'],
                   'test_revision': LOCK['test_revision'], 'staged_submission_sha256': source['submission_sha256'],
                   'network': 'managed-online' if online_enabled() else 'none', 'error_code': error,
                   'passed': 0, 'observed': 0, 'total': len(expected), 'missing': sorted(expected)}
        (out / 'report.md').write_text(f"# ProgramBench 评测未完成\n\n提交 `{source['commit']}`。"
            f"评测进程状态 `{error}`，没有可计分的结果。进程输出见 `console.log`。\n")
        save(out / 'summary.json', summary)
    return json.loads((out / 'summary.json').read_text())


def execute(repository, plan, out, llm):
    ACTIVE['phase'] = 'execution_environment'
    mode = executor.backend()
    action = plan['action']
    if action == 'project':
        return project.evaluate(repository, plan, out, llm, mode, lambda phase: ACTIVE.update(phase=phase))
    ACTIVE['phase'] = action
    if mode == 'uml':
        if action not in ('pack', 'evaluate') or not online_enabled():
            raise executor.EngineUnavailable('当前 Linux 后端支持联网的官方打包与评测。')
        from .portable_image import PortableResources
        ACTIVE['phase'] = 'preparing_task_image'
        with PortableResources(data_directory(), plan['task'], plan.get('task_image'), out).lease() as resources:
            if action == 'evaluate':
                resources.summary = evaluate_official(repository, plan, out, resources, resources.cache, resources.ref)
            else:
                source = stage_repository(repository, plan, out)
                source['task_commit'] = plan['task_commit']
                resources.summary = validate_submission(plan['task'], source, resources.cache, out,
                                                        candidate_image=resources.ref, portable=True)
            return resources.summary
    if action in ('evaluate', 'pack'):
        ACTIVE['phase'] = 'preparing_task_image'
        with Resources(data_directory(), plan['task'], plan.get('task_image'), out).lease() as resources:
            online = online_enabled()
            data = resources.cache if online else data_directory()
            pin = resources.ref if '@sha256:' in resources.ref else None
            prepare_official(plan['task'], data, lambda phase: ACTIVE.update(phase=phase),
                             prepare_test_wheels=action == 'evaluate' and not online,
                             candidate_image=pin, managed=online, seed=data_directory() if online else None)
            if action == 'evaluate':
                resources.summary = evaluate_official(repository, plan, out, resources, data, pin)
            else:
                source = stage_repository(repository, plan, out)
                source['task_commit'] = plan['task_commit']
                resources.summary = validate_submission(plan['task'], source, data, out, candidate_image=pin,
                                                        owner=resources.owner)
            return resources.summary
    if action == 'generate':
        return generate(repository, plan, out, llm)
    return replay_generated(repository, plan, out)


def result_message(out, plan, summary, analysis=None, previous=None):
    status = summary['status']
    action = plan['action']
    pull = plan.get('pull_request')
    headline = f"源码提交 {plan['commit']}。"
    if pull:
        headline = f'被测 PR #{pull}。' + headline
    if action == 'project':
        result = project.comment(summary, plan)
        headline = ''
    elif action == 'generate':
        coverage = summary['coverage']
        result = f"已验证 {summary['accepted']} 条稳定用例，运行了 {len(summary['rounds'])} 轮。"
        if coverage['ratio'] is not None:
            unit = '语句' if coverage.get('unit') == 'statements' else '行'
            result += f"源码{unit}覆盖 {coverage['ratio']:.1%}。"
        if status == 'admitted':
            result += f"当前 Issue 可用 /replay --suite {out.name[4:]} 复测。"
        else:
            result += '套件仍需审查。'
    elif action == 'pack':
        result = (f"submission.tar.gz 已通过重建，SHA-256 为 {summary['submission_sha256']}。"
                  if status == 'packed' else f"打包验证在构建阶段失败，退出码 {summary['build']['exit_code']}。未执行测试。请检查构建脚本和依赖。")
    elif action == 'evaluate':
        result = official_comment(analysis, LOCK['programbench_version'], pull, previous)
        headline = ''
    else:
        result = f"生成套件复测通过 {summary['passed']}/{summary['total']}。"
        failed = [case for case in summary['cases'] if case['status'] != 'passed']
        if failed:
            examples = '、'.join(f"`{case['id']}`" for case in failed[:5])
            result += f'\n\n未通过或运行异常 {len(failed)} 项。示例 {examples}。'
    report = {'summary': f'{result}\n\n{headline}'.strip(),
              'run': out.name, 'status': status,
              'kind': 'programbench_evaluation' if action == 'evaluate' else summary.get('kind'),
              'candidate_commit': plan['commit'], 'task': plan.get('task')}
    if pull:
        report['pr_number'] = pull
    return report


def run_event(event, body, target):
    repo, scope, issue, username = target
    ACTIVE.update(id=event.get('event_id'), phase='intent')
    action, args = issue_command(body, os.getenv('GITEA__BOT_USERNAME'), username, llm=event.get('llm'))
    ACTIVE['phase'] = 'resolve'
    if action == 'status':
        return {'summary': f'Evaluate Agent 在线。{executor.status()}使用 /catalog 查询官方任务目录。'}
    if action == 'catalog':
        matches = [row for task, row in tasks().items() if args['query'].lower() in task.lower()]
        lines = [f"测试快照 {LOCK['test_revision']}，匹配 {len(matches)} 项。"]
        lines.extend(f"- {row['id']}，{row['tests']} 条有效用例" for row in matches[:20])
        return {'summary': '\n'.join(lines)}

    event_id = int(event['event_id'])
    out = event_directory(scope, issue, event_id)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (out / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reply = out / 'reply.json'
        if reply.is_file():
            return json.loads(reply.read_text())
        ACTIVE.update(id=event_id, phase='resolve')
        marker = out / 'plan.json'
        if marker.is_file():
            plan = json.loads(marker.read_text())
        else:
            def recover(requested):
                return evidence.restore(repo, issue, username, out.parent, event_id, requested)

            plan = resolve_plan(action, args, repo, issue, body, out, event_id, llm=event.get('llm'),
                                recover=recover if _event_root.get() else None)
            save(marker, plan)
        ACTIVE.update(commit=plan['commit'], phase='execution_environment')
        summary_file = out / 'summary.json'
        if summary_file.is_file() and (out / 'report.md').is_file():
            summary = json.loads(summary_file.read_text())
        else:
            try:
                summary = execute(repo, plan, out, event.get('llm') or {})
            except (executor.EngineUnavailable, SnapshotUnavailable) as error:
                snapshot = isinstance(error, SnapshotUnavailable)
                reason = '官方测试快照暂不可用' if snapshot else '执行服务暂不可用'
                code = 'snapshot_unavailable' if snapshot else 'executor_unavailable'
                if plan['action'] != 'evaluate':
                    return failure(error, status='incomplete', code=code, llm=event.get('llm'))
                summary = dict(kind='programbench_evaluation', status='incomplete', passed=0, total=0,
                               task=plan['task'], test_revision=LOCK['test_revision'], error_code=code,
                               reason=f'{reason}。{error}', source={k: plan[k] for k in ('binary', 'script', 'selection') if k in plan})
        if plan['action'] == 'project':
            # The PR comment is the evidence. Do not publish the scratch directory.
            result = result_message(out, plan, summary)
            save(reply, result)
            return result
        ACTIVE['phase'] = 'analysis'
        analysis = previous = None
        if plan['action'] in ('evaluate', 'replay'):
            if plan['action'] == 'replay' and summary['passed'] != summary['total']:
                suite, _ = load_suite(out.parent / plan['prior'], repo)
                summary['failed_tests'] = list(replay_failures(summary, suite))
            analysis = make_analysis(summary, repo.name, issue, plan['commit'])
            if plan['action'] == 'evaluate' and summary['status'] == 'scored' and analysis['failed_tests']:
                ACTIVE['phase'] = 'failure_diagnosis'
                advisory = diagnosis.diagnose(out, analysis, plan, event.get('llm') or {})
                if advisory:
                    analysis['diagnosis'] = {**advisory, 'event_id': event_id}
            elif plan['action'] == 'evaluate' and summary['status'] != 'scored':
                ACTIVE['phase'] = 'recovery_advice'
                code = analysis['evaluation_errors']['error_code']
                analysis['recovery'] = diagnosis.recovery(incomplete_stage(code), analysis['reason'], code,
                                                         event.get('llm') or {}, compiler=analysis.get('compiler'))
                analysis['recovery']['event_id'] = event_id
            analysis = write_analysis(out, analysis)
            if plan.get('pull_request') and plan['action'] == 'evaluate' and summary['status'] == 'scored':
                source = (native_task(body) or {}).get('source') or {}
                before = (body.get('comment') or {}).get('id') or source.get('comment_id')
                previous = previous_failures(repo, analysis, username, before)
        result = result_message(out, plan, summary, analysis, previous)
        if analysis and summary['status'] == 'scored':
            result.update(passed=summary['passed'], total=summary['total'])
        if summary.get('error_code'):
            result.update(error_code=summary['error_code'], commit=plan['commit'])
        save(reply, result)
        return result


STAGES = {
    'context': '校验事件与权限', 'intent': '识别指令', 'resolve': '核对 PR 提交与任务',
    'execution_environment': '选择隔离环境', 'preparing_task_image': '准备任务镜像',
    'project_source': '读取源码与工单', 'project_plan': '选择项目测试与工单断言',
    'project_environment': '准备项目测试环境', 'project_tests': '执行项目测试',
    'acceptance': '运行工单验收检查', 'analysis': '整理结果', 'reply': '交付回帖与附件',
    'failure_diagnosis': '分析已计分的失败用例',
    'recovery_advice': '分析评测中止原因', 'preparing_test_resources': '准备官方测试快照',
    'preparing_evaluator_dependencies': '准备评测依赖',
    'pack': '打包与构建', 'official_evaluation': '官方评测', 'generate': '生成用例', 'replay': '复测套件',
}


def failure(error, *, status='error', code=None, llm=None):
    phase = ACTIVE.get('phase', 'context')
    stage = STAGES.get(phase, '准备评测资源')
    if isinstance(error, subprocess.TimeoutExpired):
        detail = f'运行超过 {error.timeout} 秒。'
    elif isinstance(error, subprocess.CalledProcessError):
        detail = f'隔离命令返回退出码 {error.returncode}。'
    elif isinstance(error, FileNotFoundError):
        detail = '执行环境缺少必要的文件或工具。'
    elif isinstance(error, PermissionError):
        detail = '访问受限，请检查仓库授权和容器权限。'
    elif isinstance(error, TimeoutError):
        detail = '等待外部服务超时。'
    elif isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError):
        detail = project.clean(str(error))
    else:
        detail = type(error).__name__ + '，未取得有效结果。'
    remedy = {
        'intent': '请明确要执行的操作，例如 `@evaluate-agent /evaluate` 或 `@evaluate-agent /generate`。',
        'resolve': '请核对当前 PR 的提交、任务 ID 或历史套件，在原讨论重新触发。',
        'project_plan': '请检查测试入口、关联工单与模型连接，再在当前 PR 重试。',
        'project_source': '请检查固定提交的可读权限及源码归档。',
        'project_tests': '请检查测试入口与环境依赖，排查后对相同提交重试。',
        'acceptance': '请检查工单验收条件和项目所需的执行环境。',
    }.get(phase, '请核对隔离环境、依赖和服务状态，解决后对同一提交重试。')
    tests = '未执行测试'
    if phase in ('project_tests', 'acceptance', 'analysis', 'official_evaluation', 'generate', 'replay', 'reply'):
        tests = '未能确认完整测试结果'
    commit = ACTIVE.get('commit')
    ref = f' · 提交 `{commit}`' if commit and SHA.fullmatch(commit) else ''
    report = {'status': status, 'stage': phase, 'candidate_commit': commit,
              'error_code': code or phase + '_failed'}
    if llm and phase in ('preparing_task_image', 'preparing_test_resources', 'preparing_evaluator_dependencies',
                          'execution_environment', 'official_evaluation', 'pack'):
        recovery = diagnosis.recovery(stage, detail, code or phase + '_failed', llm)
        report['recovery'] = {**recovery, 'event_id': ACTIVE.get('id')}
        if recovery.get('advice'):
            remedy = recovery['advice']
    message = (f'## 评测未完成 · {stage}\n\n{tests}，本轮不计分{ref}。'
               f'\n\n**原因**　{detail}\n\n{remedy}')
    return {'summary': message, **report}


def handle(event, body=None, target=None):
    ACTIVE.clear()
    ACTIVE.update(id=event.get('event_id'), phase='context')
    try:
        if body is None:
            body = event_body(event)
        if target is None:
            target = context(event, body)
        return run_event(event, body, target)
    except Exception as error:
        # Do not dump argv, environment, model responses or service credentials.
        return failure(error, llm=event.get('llm'))
    finally:
        ACTIVE.clear()


def issue_result(out, summary):
    path = out / 'failure-analysis.json'
    if path.is_file():
        analysis = json.loads(path.read_text())
        branches = analysis.pop('junit_branches', [])
        archive = out / 'failure-analysis.zip'
        if archive.is_file():
            analysis['attachment_sha256'] = digest(archive)
            if branches:
                analysis['junit_attachment'] = {'sha256': analysis['attachment_sha256'], 'branches': branches}
        summary += '\n\n' + issue_feedback(analysis)
    return summary


def publish(target, event_id, report):
    repo, scope, issue, username = target
    ACTIVE.update(id=event_id, phase='reply')
    out = event_directory(scope, issue, event_id)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (out / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        archive = None if report.get('kind') == 'programbench_evaluation' else evidence.package(out)
        recorded = out / 'reply-comment.json'
        if recorded.is_file():
            result_comment_id = json.loads(recorded.read_text())
        else:
            message = issue_result(out, report['summary']) + evidence.suite_marker(out, event_id, report)
            result_comment_id = repo.reply(issue, event_id, username, message)
            save(recorded, result_comment_id)
        for attachment in (out / 'failure-analysis.zip', archive):
            if attachment and attachment.is_file():
                try:
                    repo.attach_report(result_comment_id, attachment)
                except (ValueError, OSError) as error:
                    raise OSError('Evidence upload failed') from error
    return result_comment_id


def complete_event(event):
    event_id = int(event['event_id'])
    body = event_body(event)
    native = native_task(body)
    try:
        target = context(event, body)
        if native is None:
            report = handle(event, body, target)
            if report.get('run') or report.get('stage'):
                report['result_comment_id'] = publish(target, event_id, report)
            RUNTIME.ack(event_id, report)
            return
        repo, scope, issue, username = target
        task_repo, source = native['repository'], native['source']
        base = task_repo['base_revision']
        comment_id = (body.get('comment') or {}).get('id')
        if (native.get('version') not in (RUNTIME_PROTOCOL, TASK_CONTRACT) or native.get('phase') != 'native'
                or not native.get('task_id') or native['task_id'] != event.get('delivery_id')
                or not re.fullmatch(r'[0-9a-f]{64}', native['context_sha256'])
                or task_repo['id'] != scope or task_repo['full_name'] != repo.name
                or (base and not SHA.fullmatch(base)) or source['issue_number'] != issue
                or source['comment_id'] <= 0 or (comment_id is not None and comment_id != source['comment_id'])):
            raise ValueError('原生任务与当前事件或 Issue 的绑定不一致。')

        report = handle(event, body, target)
        result_comment_id = publish(target, event_id, report)
        result = {
            'version': native['version'], 'task_id': native['task_id'],
            'context_sha256': native['context_sha256'], 'base_revision': base,
            'result_comment_id': result_comment_id,
            'message': report['summary'].encode()[:NATIVE_MESSAGE_BYTES].decode(errors='ignore'),
            'report': report,
            'status': 'failed' if report.get('status') in ('error', 'incomplete', 'build_failed') else 'completed',
        }
    except (ValueError, KeyError, TypeError) as error:
        detail = str(error)[:350] if isinstance(error, ValueError) else type(error).__name__
        RUNTIME.fail(event_id, '交付失败，未确认完整结果。请检查事件绑定与回帖权限。' + project.clean(detail))
    else:
        RUNTIME.ack(event_id, result)
    finally:
        ACTIVE.clear()


def register():
    scope = requested_scope()
    response = RUNTIME.register({'version': MANIFEST['runtime_contract'], 'runtime_protocol': RUNTIME_PROTOCOL,
        'task_contract': MANIFEST['task_contract'], 'execution_mode': MANIFEST['execution_mode'],
        'runtime_features': ['task-one-shot/v1', 'native-results/v1'],
        'workspace_mode': MANIFEST['workspace_mode'], 'launch_kind': MANIFEST['launch_kind'],
        'subscribed_events': MANIFEST['subscriptions'], 'agent_card': MANIFEST['agent_card'],
        'scope': scope,
        'service_account': {'username': os.getenv('GITEA__BOT_USERNAME', 'evaluate-agent-bot'),
                            'full_name': 'Evaluate Agent', 'repo_permission': 'read',
                            'token_scopes': ['read:repository', 'write:issue']}})
    repo_id = bind(scope, response)
    ready(repo_id)


def keep_alive():
    while True:
        try:
            RUNTIME.heartbeat()
            event = ACTIVE.copy()
            if event.get('id'):
                RUNTIME.progress(event['id'], event['phase'])
        except (ValueError, OSError) as error:
            print('heartbeat retry', type(error).__name__, flush=True)
        time.sleep(15)


def process_event(event):
    # Keep publication receipts only for transport retries within this call.
    with tempfile.TemporaryDirectory(prefix='evaluate-') as folder:
        token = _event_root.set(Path(folder))
        try:
            for attempt in range(3):
                try:
                    complete_event(event)
                    return
                except OSError:
                    if attempt == 2:
                        RUNTIME.fail(int(event['event_id']), '评测结果或附件交付未确认，请核对原评论后重试。')
                        return
                    time.sleep(2 ** attempt)
        finally:
            _event_root.reset(token)


def main():
    print(executor.status(), flush=True)
    register()
    threading.Thread(target=janitor, args=(data_directory(),), daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    while True:
        try:
            event = RUNTIME.next_event()
            if event:
                process_event(event)
                continue
        except (ValueError, KeyError, TypeError, OSError) as error:
            print('event transport retry', type(error).__name__, flush=True)
        time.sleep(2)


if __name__ == '__main__':
    main()
