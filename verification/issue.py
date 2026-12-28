"""Resolve manual Issue requests and pin inputs before starting a job."""
import argparse
import json
import re
import shlex
from urllib.parse import unquote

from .catalog import has_task
from . import candidate, intent, project, task_reference
from .devstar import RUNTIME_PROTOCOL, TASK_CONTRACT
from .repository import SHA
from .repository_generation import CONTINUATION_ROUNDS, MAX_ROUNDS, ROUND_LIMIT
from .source import safe_path
from .submission import TASK_MANIFEST, source_directory, task_manifest

ACTIONS = 'status|catalog|pack|evaluate|generate|replay'
SLASH = re.compile(r'^/(%s)(?=\s|$)' % ACTIONS)
CONTINUE = re.compile(r'继续\s*(?:迭代|生成|补充)|^(?:please\s+)?(?:continue|extend)\s+(?:the\s+)?(?:tests?|suite)', re.I)
GENERATE = re.compile(r'(?:生成|编写|创建)[^。！？\n]{0,40}(?:测试|用例)|^(?:please\s+)?(?:generate|create|write)\b[^.!?\n]{0,60}tests?\b', re.I)
REPLAY = re.compile(r'复测|重跑(?:生成的)?(?:测试|用例)|^(?:please\s+)?(?:replay|rerun)\b', re.I)
EVALUATE = re.compile(
    r'^(?:请(?:先|你)?\s*)?(?:帮我\s*|麻烦\s*|开始\s*)?(?:运行\s*|执行\s*|进行\s*|做\s*|跑一下\s*)?'
    r'(?:ProgramBench\s*)?(?:官方\s*)?(?:评测|复评|测试)(?=$|[\s。！!，,：:]|一下|当前|这|候选|代码|源码|本仓库|修复后)'
    r'|^(?:请|帮我|麻烦|开始|直接)[^。\n]{0,40}?(?:评测一下|评测(?:当前|这|候选|代码)|跑(?:一下)?评测)'
    r'|^(?:please\s+)?(?:evaluate|grade|run\s+(?:the\s+)?(?:official|benchmark)\s+tests?)\b',
    re.I,
)


class Commands(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def command(line):
    first = line.strip().split('\n', 1)[0]
    first = re.sub(r'^@[\w.-]+\s+', '', first)
    match = SLASH.match(first)
    if not match:
        raise ValueError('可用命令为 /status、/catalog、/pack、/evaluate、/generate 和 /replay。')
    action = match[1]
    parser = Commands(prog='/' + action, add_help=False)
    if action == 'catalog':
        parser.add_argument('query', nargs='?', default='')
    if action in ('pack', 'evaluate'):
        parser.add_argument('task', nargs='?')
    if action in ('pack', 'evaluate', 'generate', 'replay'):
        parser.add_argument('--commit')
    if action == 'generate':
        parser.add_argument('--rounds', type=int, choices=range(1, MAX_ROUNDS + 1))
    if action == 'replay':
        parser.add_argument('--suite', type=int)
    spec = vars(parser.parse_args(shlex.split(first[match.end():])))
    if spec.get('task') is not None and not has_task(spec['task']):
        raise ValueError('未知 ProgramBench 任务，请用 /catalog 查询完整任务 ID。')
    if spec.get('commit') is not None and not SHA.fullmatch(spec['commit']):
        raise ValueError('请提供完整的 40 位提交 SHA。')
    if spec.get('suite') is not None and spec['suite'] <= 0:
        raise ValueError('套件运行编号必须为正整数。')
    return action, spec


def native_task(body):
    # Legacy events have both an instruction-only task and a runtime_task.
    if 'runtime_task' in body:
        return body['runtime_task']
    task = body.get('task') or {}
    if task.get('phase') == 'native' and task.get('version') == TASK_CONTRACT:
        return task
    return None


def task_instruction(body):
    task = body.get('task') or {}
    if task.get('version') == TASK_CONTRACT:
        return (task.get('instruction') or '').strip()
    native = native_task(body) or {}
    if native.get('version') == RUNTIME_PROTOCOL and native.get('phase') == 'native':
        return (native.get('goal') or '').strip()
    if body.get('source_event') in ('issue_comment', 'pull_request_comment'):
        return (body.get('instruction') or '').strip()
    return ''


def comment_source(body):
    task_source = (body.get('task') or {}).get('source') or {}
    source = body.get('source_event') or task_source.get('source_event') or body.get('source')
    return source.get('kind') if isinstance(source, dict) else source


def pull_request_number(body):
    if comment_source(body) != 'pull_request_comment':
        return None
    task_source = (body.get('task') or {}).get('source') or {}
    pull = body.get('pull_request') or task_source.get('pull_request') or {}
    issue = (body.get('issue') or {}).get('number')
    number = pull.get('number') or issue
    if type(number) is not int or number <= 0 or (issue is not None and number != issue):
        raise ValueError('DevStar 未提供有效的 PR 评论绑定。')
    return number


def issue_command(body, *bot_names, llm=None):
    comment = body.get('comment') or {}
    comment_text = (comment.get('body') or '').strip()
    delivered = (body.get('command') or '').strip()
    if body.get('action') not in (None, 'created') or any(
            user.get('is_bot') for user in (body.get('sender') or {}, comment.get('user') or {})):
        raise ValueError('请由仓库成员发出新的 Issue 或 PR 评论。')
    names = ('evaluate-agent', *filter(None, bot_names))
    mention = re.compile(r'(?<![\w@.-])@(?:' + '|'.join(map(re.escape, names)) + r')(?![\w.-])', re.I)
    comment_sources = ('issue_comment', 'pull_request_comment')
    source = comment_source(body)
    instruction = task_instruction(body)
    if instruction:
        if source not in comment_sources:
            raise ValueError('请在目标仓库的 Issue 或 PR 发出请求。')
        first = mention.sub('', instruction.split('\n', 1)[0]).strip(' ,，')
    else:
        # A legacy platform may put an explicit command in a separate field.
        for line in (comment_text, delivered):
            prefix = mention.match(line)
            candidate = line[prefix.end():].strip() if prefix else line
            if SLASH.match(candidate):
                return command(candidate)
        if source not in comment_sources or not mention.search(comment_text):
            raise ValueError('请在 Issue 或 PR 中 @evaluate-agent 发出评测、生成或复测请求。')
        first = mention.sub('', comment_text.split('\n', 1)[0]).strip(' ,，')
    if SLASH.match(first):
        return command(first)
    first = intent.normalize(first)
    intent.guard(first)
    if CONTINUE.search(first):
        action, spec = command('/generate')
        return action, {**spec, 'continue': True}
    if REPLAY.search(first):
        return command('/replay')
    if GENERATE.search(first):
        return command('/generate')
    if EVALUATE.search(first):
        return command('/evaluate')
    return command('/' + intent.infer(first, llm))


def linked_revisions(repository, text):
    prefix = re.escape(f'{repository.platform}/{repository.name}')
    return [(sha, unquote(path or '')) for sha, path in re.findall(
        r'(?<![\w/:])' + prefix + r'/(?:src/commit|commit)/([0-9a-f]{40})(?:/([^\s<>()[\]"?#]+))?(?=$|[\s<>()[\]"?#])', text)]


def requested_revision(repository, text):
    refs = {sha for sha, _ in linked_revisions(repository, text)}
    if len(refs) > 1:
        raise ValueError('请求里有多个源码提交，请用 --commit 指定要评测的版本。')
    return next(iter(refs), None)


def delivery_at(repository, ref):
    raw = repository.file('candidate.json', ref, optional=True, limit=65536)
    if raw is None:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict) or 'task_commit' not in data or 'source_dir' not in data:
        return None
    task_ref, task = data['task_commit'], data.get('task')
    if (data.get('schema_version') != 1 or not isinstance(task_ref, str) or not SHA.fullmatch(task_ref)
            or not isinstance(task, str) or not has_task(task)):
        raise ValueError('候选交付清单中的任务或任务提交无效。')
    delivery = {'task_ref': task_ref, 'task_id': task, 'source_dir': safe_path(data['source_dir']).as_posix()}
    if (image := data.get('task_image')) is not None:
        if not isinstance(image, str) or not re.fullmatch(r'programbench/[a-z0-9_.-]+@sha256:[0-9a-f]{64}', image):
            raise ValueError('候选交付清单中的任务镜像摘要无效。')
        delivery['task_image'] = image
    return delivery


def latest_delivery(repository, issue, current_comment):
    comments = []
    page = 1
    while True:
        rows = repository.api(f'/issues/{issue}/comments?limit=50&page={page}')
        comments.extend(row for row in rows if current_comment is None or int(row['id']) < current_comment)
        if len(rows) < 50:
            break
        page += 1
    checked = {}
    for row in sorted(comments, key=lambda item: int(item['id']), reverse=True):
        text = row.get('body') or ''
        refs = set(linked_revisions(repository, text))
        eligible = set()
        for ref, linked_path in refs:
            if not linked_path:
                continue
            if ref not in checked:
                checked[ref] = delivery_at(repository, ref)
            data = checked[ref]
            if data and linked_path.rstrip('/') in (data['source_dir'], 'candidate.json'):
                if 'task_image' in data:
                    user = row.get('user') or {}
                    if not (user.get('is_bot') is True or (user.get('restricted') is True and user.get('active') is False)):
                        continue
                    prs = set(re.findall(r'\[源码 PR #([1-9][0-9]*)\]\(', text))
                    if len(prs) != 1 or not re.search(r'^<!-- dsh-result:[0-9]+ -->$', text, re.M):
                        continue
                    pr = repository.api('/pulls/' + prs.pop())
                    head = pr.get('head') or {}
                    if (pr.get('state') != 'open' or head.get('sha') != ref
                            or (head.get('repo') or {}).get('full_name') != repository.name
                            or not re.fullmatch(rf'solver/dsh-issue-{issue}-event-[1-9][0-9]*', head.get('ref', ''))):
                        raise ValueError('DSH 工单交付的固定提交与当前 PR 不一致，请让 DSH 更新交付或显式指定提交。')
                eligible.add(ref)
        if len(eligible) > 1:
            raise ValueError('最近的交付包含多个候选，请用 --commit 明确选择。')
        if eligible:
            return eligible.pop()
    return None


def resolve_source(repository, issue, body, *, requested_commit=None, requested_task=None, find_delivery=False):
    if number := pull_request_number(body):
        return resolve_pull_source(repository, number, body, requested_commit, requested_task, find_delivery)
    comment = body.get('comment') or {}
    ref = (requested_commit or requested_revision(repository, task_instruction(body))
           or requested_revision(repository, comment.get('body') or ''))
    native = native_task(body) or {}
    if ref is None and find_delivery:
        issue_body = (body.get('issue') or {}).get('body')
        if issue_body is None and isinstance(native.get('context'), dict):
            issue_body = (native['context'].get('issue') or {}).get('body')
        if issue_body is None:
            issue_body = repository.api(f'/issues/{issue}').get('body') or ''
        ref = requested_revision(repository, issue_body)
        if ref is None:
            comment_id = comment.get('id') or body.get('comment_id')
            ref = latest_delivery(repository, issue, int(comment_id) if comment_id else None)
    head = (native.get('repository') or {}).get('base_revision') or repository.default_head()
    ref = ref or head
    delivery = delivery_at(repository, ref) if find_delivery else None
    task_ref = delivery['task_ref'] if delivery else head
    settings = repository.file(TASK_MANIFEST, task_ref, optional=True, limit=65536)
    if settings is None and not delivery and ref != head:
        task_ref = ref
        settings = repository.file(TASK_MANIFEST, task_ref, optional=True, limit=65536)
    manifest = task_manifest(settings) if settings is not None else {}
    task = manifest.get('task_id') or (delivery or {}).get('task_id') or requested_task
    if ((requested_task and task != requested_task)
            or (delivery and task != delivery['task_id'])):
        raise ValueError('指定任务与仓库配置或候选交付的任务 ID 不一致。')
    configured = manifest.get('solution_dir')
    if delivery:
        expected = configured or delivery['source_dir']
        if expected != delivery['source_dir']:
            raise ValueError('候选源码目录与任务清单不一致。')
        configured = expected
    directory = source_directory(configured, lambda: repository.is_directory('solution', ref))
    resolved = {'task': task, 'task_commit': task_ref if task else None, 'commit': ref, 'source_dir': directory}
    if delivery and 'task_image' in delivery:
        resolved['task_image'] = delivery['task_image']
    return resolved


def resolve_pull_source(repository, number, body, requested_commit, requested_task, find_delivery):
    pull = repository.api(f'/pulls/{number}')
    head = pull.get('head') or {}
    base = pull.get('base') or {}
    ref = head.get('sha', '')
    task_ref = base.get('sha', '')
    if (pull.get('state') != 'open' or (head.get('repo') or {}).get('full_name') != repository.name
            or not SHA.fullmatch(ref) or not SHA.fullmatch(task_ref)):
        raise ValueError('评测需要同仓、开放且具有有效头提交的 PR。')
    native = native_task(body) or {}
    event_ref = (native.get('repository') or {}).get('base_revision')
    if any(pinned and pinned != ref for pinned in (requested_commit, event_ref)):
        raise ValueError('PR 头提交与请求不一致，请在 PR 对当前提交重新发起评测。')

    settings = repository.file(TASK_MANIFEST, task_ref, optional=True, limit=65536)
    if settings is None:
        settings = repository.file(TASK_MANIFEST, ref, optional=True, limit=65536)
        if settings is not None:
            task_ref = ref
    manifest = task_manifest(settings) if settings is not None else {}
    configured_task = manifest.get('task_id')
    if configured_task and requested_task and configured_task != requested_task:
        raise ValueError('指定任务与仓库任务清单不一致。')
    task = configured_task or requested_task
    # Keep support for existing source-only deliveries whose task is in the candidate metadata.
    delivery = delivery_at(repository, ref) if find_delivery and not task else None
    directory = manifest.get('solution_dir')
    if delivery:
        task, task_ref, directory = delivery['task_id'], delivery['task_ref'], delivery['source_dir']
    result = {'task': task, 'task_commit': task_ref if task else None, 'commit': ref, 'pull_request': number,
              'source_dir': source_directory(directory, lambda: repository.is_directory('solution', ref))}
    if find_delivery and not manifest and not delivery:
        result['pr_base'] = task_ref
    elif find_delivery:
        # Preconfigured deliveries skip candidate selection, but may not override
        # a contradictory task explicitly named in the issue or this request.
        linked = project.linked_issue(repository, pull)
        request = task_instruction(body) or (body.get('comment') or {}).get('body', '')
        fields = task_reference.context(linked, pull.get('title'), pull.get('body'), request)
        task_reference.resolve(fields, candidate.TREES, requested=task)
    if delivery and 'task_image' in delivery:
        result['task_image'] = delivery['task_image']
    return result


def latest_suite(issue_dir, event_id, requested=None):
    earlier = sorted((int(folder.name[4:]), folder) for folder in issue_dir.glob('run-*')
                     if folder.name[4:].isdecimal() and int(folder.name[4:]) < event_id)
    for number, folder in reversed(earlier):
        if requested is not None and number != requested:
            continue
        if all((folder / name).is_file() for name in ('reply.json', 'suite.json', 'evaluation-spec.json')):
            reply = json.loads((folder / 'reply.json').read_text())
            if reply.get('status') == 'admitted' and reply.get('kind') == 'repository_campaign':
                return folder
    return None


def resolve_plan(action, args, repository, issue, body, out, event_id, *, recover=None, llm=None):
    def find_previous(requested=None):
        previous = latest_suite(out.parent, event_id, requested)
        if previous is None and recover:
            return recover(requested)
        return previous

    prior = None
    if action == 'replay' or (action == 'generate' and args.get('continue')):
        prior = find_previous(args.get('suite'))
        if prior is None:
            raise ValueError('当前 Issue 还没有可用于复测或续跑的有效套件，请先生成测试用例。')
    if action == 'generate' and prior:
        plan = json.loads((prior / 'plan.json').read_text())
        return {**plan, 'action': 'generate', 'prior': prior.name, 'rounds': args.get('rounds') or CONTINUATION_ROUNDS}
    source = resolve_source(repository, issue, body, requested_commit=args.get('commit'),
                            requested_task=args.get('task'), find_delivery=action in ('pack', 'evaluate', 'replay'))
    if action in ('pack', 'evaluate') and source.get('pr_base'):
        request = task_instruction(body) or (body.get('comment') or {}).get('body', '')
        info = project.context(repository, source)
        candidate.select(repository, source, info, request, llm=llm)
        if action == 'evaluate' and source.get('task') and intent.configured(llm):
            # Keep the original request with the pinned plan, never in the SDK job.
            goal = info.get('issue') or {}
            # A PR describes the implementation. Never present its choices as user requirements.
            requirement = '\n'.join([goal.get('title', ''), goal.get('body', '')]).strip()[:1800]
            source['diagnosis_request'] = requirement
            source['diagnosis_delivery'] = info.get('pr', '')[:1800 - len(requirement)]
        if source.get('selection'):
            # Model inference can outlast a push. Do not attach an old choice to a newer PR.
            pr = repository.api(f'/pulls/{source["pull_request"]}')
            if (pr.get('state') != 'open' or pr['head']['sha'] != source['commit']
                    or pr['base']['sha'] != source['pr_base']):
                raise ValueError('AI 识别期间 PR 提交已变化，请针对当前版本重新评测。')
        if source.get('binary') and action == 'pack':
            raise ValueError('单独的 ELF 只能直接评测。/pack 需要可重建的源码和构建入口。')
    if action == 'pack' and source['task'] is None:
        raise ValueError('请在任务清单配置 ProgramBench 任务，或用 /pack <任务ID> 指定任务。')
    if action == 'evaluate' and source['task'] is None:
        request = task_instruction(body) or (body.get('comment') or {}).get('body', '')
        if task_reference.OFFICIAL.search(request):
            raise ValueError('没有找到 ProgramBench 任务，请用 /evaluate <任务 ID> 指定。')
        prior = find_previous()
        if prior is not None:
            action = 'replay'
        elif source.get('pull_request'):
            action = 'project'
            source['source_dir'] = None
        else:
            raise ValueError('没有找到 ProgramBench 任务或已收录套件。请用 /evaluate <任务ID> 指定任务，或在普通项目的源码 PR 下请求评测。')
    if action == 'replay':
        baseline = json.loads((prior / 'plan.json').read_text())
        # Replay uses the reference specification's layout, even if other folders were added later.
        source['source_dir'] = baseline['source_dir']
    return {'action': action, **source, 'prior': prior.name if prior else None,
            'rounds': args.get('rounds') or ROUND_LIMIT}
