"""Serve one final DevStar Issue reply per event and retain evidence locally."""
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

from .catalog import LOCK, ROOT, tasks
from .devstar import DevStarEvents, RUNTIME_PROTOCOL
from .docker_io import docker, evaluation_label
from .issue import issue_command, resolve_plan
from .repository import Repository, SHA
from .repository_generation import build_command, generate_repository
from .sandbox import build_candidate, cleanup
from .resources import prepare_official
from .submission import SUBMISSION, stage_repository, validate_submission
from .suites import REPOSITORY_RUNNER, canonical, read_suite, replay

RUNTIME = DevStarEvents()
MANIFEST = json.loads((ROOT / '.devstar/agent.json').read_text())
ACTIVE = {}


def data_directory():
    return Path(os.getenv('VE_DATA_DIR', '/opt/verification-data')).resolve()


def state_directory():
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
    if (body.get('pull_request') is not None or issue.get('pull_request') is not None
            or task_source.get('type') == 'pull_request' or body.get('source_event') == 'pull_request_comment'):
        raise ValueError('请在目标仓库的 Issue 发出请求。')
    source = body.get('source')
    issue_number = issue.get('number') or body.get('issue_number')
    if not issue_number and isinstance(source, dict):
        issue_number = source.get('issue_number')
    number = int(issue_number or 0)
    if number <= 0:
        raise ValueError('DevStar 未提供有效的 Issue 编号。')

    scope = int(os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'])
    repositories = (body.get('repository') or {}, event.get('repository') or {})
    for item in repositories:
        if item.get('id') is not None and int(item['id']) != scope:
            raise ValueError('请求不属于此 Agent 注册的仓库。')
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


def evaluate_official(repository, plan, out):
    ACTIVE['phase'] = 'pack'
    source = stage_repository(repository, plan, out, reuse_archive=True)
    source['task_commit'] = plan['task_commit']
    save(out / 'job.json', {'task': plan['task'], 'source': source,
                             'archive': str(out / SUBMISSION), 'data': str(data_directory())})
    # Only the controller holds the service credentials. The SDK worker receives paths and pinned metadata.
    allowed = ('PATH', 'LANG', 'LC_ALL', 'VE_REPO_IMAGE')
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    env.update(HOME='/tmp', DOCKER_CONFIG=str(out / 'empty-docker-config'))
    ACTIVE['phase'] = 'official_evaluation'
    try:
        with (out / 'console.log').open('wb') as log:
            completed = subprocess.run([sys.executable, '-m', 'verification.worker', str(out)], cwd=ROOT,
                                       env=env, stdout=log, stderr=subprocess.STDOUT, timeout=7200)
    finally:
        try:
            remaining = docker('ps', '-aq', '--filter', 'label=' + evaluation_label(out), timeout=30).decode().split()
        except (OSError, subprocess.SubprocessError):
            remaining = []
        if remaining:
            cleanup('rm', '-f', *remaining)
    if completed.returncode:
        raise ValueError('官方评测执行失败。请核对任务资源和此次运行的 console.log。')
    return json.loads((out / 'summary.json').read_text())


def execute(repository, plan, out, llm):
    action = plan['action']
    if action in ('evaluate', 'pack'):
        prepare_official(plan['task'], data_directory(), lambda phase: ACTIVE.update(phase=phase))
    if action == 'evaluate':
        return evaluate_official(repository, plan, out)
    if action == 'pack':
        source = stage_repository(repository, plan, out)
        source['task_commit'] = plan['task_commit']
        return validate_submission(plan['task'], source, data_directory(), out)
    if action == 'generate':
        return generate(repository, plan, out, llm)
    return replay_generated(repository, plan, out)


def result_message(out, plan, summary):
    status = summary['status']
    action = plan['action']
    location = '/'.join(out.parts[-4:])
    headline = f"源码提交 {plan['commit']}。"
    if action == 'generate':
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
        result = (f"submission.tar.gz 已通过离线重建，SHA-256 为 {summary['submission_sha256']}。"
                  if status == 'packed' else f"已生成归档，离线构建退出码为 {summary['build']['exit_code']}。")
    else:
        label = f"ProgramBench 官方评测（{plan['task']}）" if action == 'evaluate' else '生成套件复测'
        result = (f"{label}通过 {summary['passed']}/{summary['total']}。"
                  if status == 'scored' else f'{label}未完整完成，请查看工作目录报告。')
        if action == 'evaluate':
            failed = summary.get('failed_tests', [])
            if status == 'incomplete':
                result += f"已记录 {summary['observed']}/{summary['total']} 项官方测试。"
        else:
            failed = [case for case in summary['cases'] if case['status'] != 'passed']
        if failed:
            examples = '、'.join(f"`{case['id']}`" for case in failed[:5])
            result += f'\n\n未通过或运行异常 {len(failed)} 项。示例 {examples}。'
    return {'summary': f'{result}\n\n{headline}\n\n本地运行目录 {location}。',
            'run': out.name, 'status': status, 'kind': summary.get('kind'),
            'candidate_commit': plan['commit'], 'task': plan.get('task')}


def run_event(event, body, target):
    repo, scope, issue, username = target
    action, args = issue_command(body, os.getenv('GITEA__BOT_USERNAME'), username)
    if action == 'status':
        return {'summary': 'Evaluate Agent 在线。使用 /catalog 查询官方任务目录。'}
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
        ACTIVE.update(id=event_id, phase=action)
        marker = out / 'plan.json'
        if marker.is_file():
            plan = json.loads(marker.read_text())
        else:
            plan = resolve_plan(action, args, repo, issue, body, out, event_id)
            save(marker, plan)
        summary_file = out / 'summary.json'
        if summary_file.is_file() and (out / 'report.md').is_file():
            summary = json.loads(summary_file.read_text())
        else:
            summary = execute(repo, plan, out, event.get('llm') or {})
        result = result_message(out, plan, summary)
        save(reply, result)
        return result


def handle(event, body=None, target=None):
    try:
        if body is None:
            body = event_body(event)
        if target is None:
            target = context(event, body)
        return run_event(event, body, target)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        detail = str(error)[:350] if isinstance(error, ValueError) else type(error).__name__
        return {'summary': 'Evaluate Agent 未能完成任务。\n\n' + detail, 'status': 'error'}
    finally:
        ACTIVE.clear()


def complete_event(event):
    event_id = int(event['event_id'])
    body = event_body(event)
    native = body.get('runtime_task')
    if native is None:
        RUNTIME.ack(event_id, handle(event, body))
        return

    try:
        target = context(event, body)
        repo, scope, issue, username = target
        task_repo, source = native['repository'], native['source']
        base = task_repo['base_revision']
        comment_id = (body.get('comment') or {}).get('id')
        if (native.get('version') != RUNTIME_PROTOCOL or native.get('phase') != 'native'
                or not native.get('task_id') or native['task_id'] != event.get('delivery_id')
                or not re.fullmatch(r'[0-9a-f]{64}', native['context_sha256'])
                or task_repo['id'] != scope or task_repo['full_name'] != repo.name
                or (base and not SHA.fullmatch(base)) or source['issue_number'] != issue
                or source['comment_id'] <= 0 or (comment_id is not None and comment_id != source['comment_id'])):
            raise ValueError('原生任务与当前事件或 Issue 的绑定不一致。')

        report = handle(event, body, target)
        ACTIVE.update(id=event_id, phase='reply')
        out = event_directory(scope, issue, event_id)
        out.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (out / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            recorded = out / 'reply-comment.json'
            if recorded.is_file():
                result_comment_id = json.loads(recorded.read_text())
            else:
                result_comment_id = repo.reply(issue, event_id, username, report['summary'])
                save(recorded, result_comment_id)
        result = {
            'version': RUNTIME_PROTOCOL, 'task_id': native['task_id'],
            'context_sha256': native['context_sha256'], 'base_revision': base,
            'result_comment_id': result_comment_id, 'message': report['summary'], 'report': report,
            'status': 'failed' if report.get('status') in ('error', 'incomplete', 'build_failed') else 'completed',
        }
    except (ValueError, KeyError, TypeError) as error:
        detail = str(error)[:350] if isinstance(error, ValueError) else type(error).__name__
        RUNTIME.fail(event_id, 'Evaluate Agent 未能交付结果。' + detail)
    else:
        RUNTIME.ack(event_id, result)
    finally:
        ACTIVE.clear()


def register():
    RUNTIME.register({'version': MANIFEST['runtime_contract'], 'runtime_protocol': RUNTIME_PROTOCOL,
        'task_contract': MANIFEST['task_contract'], 'execution_mode': MANIFEST['execution_mode'],
        'runtime_features': ['task-one-shot/v1', 'native-results/v1'],
        'workspace_mode': MANIFEST['workspace_mode'], 'launch_kind': MANIFEST['launch_kind'],
        'subscribed_events': MANIFEST['subscriptions'], 'agent_card': MANIFEST['agent_card'],
        'scope': {'kind': 'repository', 'repo_id': int(os.environ['DEVSTAR_AGENT_SCOPE_REPO_ID'])},
        'service_account': {'username': os.getenv('GITEA__BOT_USERNAME', 'evaluate-agent-bot'),
                            'full_name': 'Evaluate Agent', 'repo_permission': 'read',
                            'token_scopes': ['read:repository', 'write:issue']}})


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


def main():
    register()
    threading.Thread(target=keep_alive, daemon=True).start()
    while True:
        try:
            event = RUNTIME.next_event()
            if event:
                for attempt in range(3):
                    try:
                        complete_event(event)
                        break
                    except OSError:
                        if attempt == 2:
                            raise
                        time.sleep(2 ** attempt)
                continue
        except (ValueError, KeyError, TypeError, OSError) as error:
            print('event transport retry', type(error).__name__, flush=True)
        time.sleep(2)


if __name__ == '__main__':
    main()
