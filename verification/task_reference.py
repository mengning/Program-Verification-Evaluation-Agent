"""Resolve explicit ProgramBench references, without guessing from repository names."""
import re


OFFICIAL = re.compile(r'ProgramBench|官方(?:评测|测试|用例)', re.I)
INSTANCE = re.compile(r'(?<![\w.-])[\w.-]{1,100}__[\w.-]{1,100}\.[a-f0-9]{7,40}(?![\w-]|\.[\w-])',
                      re.I | re.ASCII)
# Names such as run, age and loop also occur in ordinary software requests.
# Accept short names only in a ProgramBench declaration, never by substring.
NAME = re.compile(
    r'(?<![a-z0-9_])ProgramBench(?![a-z0-9_])[ \t]*(?:的[ \t]*)?'
    r'(?P<label>(?:官方)?任务(?:[ \t]*(?:名称|编号|ID))?|task\b(?:[ \t]+id)?|评测)?'
    r'[ \t]*(?:为|是|[:：=])?[ \t]*[`*「“"]*(?P<name>[a-z0-9][a-z0-9_./-]*)', re.I | re.ASCII)


def context(issue, title, description, request):
    issue = issue or {}
    return [('issue', issue.get('title', '') + '\n' + issue.get('body', '')),
            ('pr', (title or '')[:240] + '\n' + (description or '')[:3200]), ('request', request)]


def declarations(text, catalog):
    """Return candidate sets. A repeated name can be narrowed by a full ID."""
    text = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('>'))
    by_id = {task.lower(): task for task in catalog}
    for match in INSTANCE.finditer(text):
        task = by_id.get(match[0].lower())
        if not task:
            raise ValueError('任务 ID 与 ProgramBench 目录不一致，请用 /catalog 核对完整任务 ID。')
        yield {task}
    for match in NAME.finditer(text):
        name = match['name'].lower().rstrip('.')
        if name in by_id:
            continue
        options = {task for task in catalog if task.split('__', 1)[1].rsplit('.', 1)[0].lower() == name}
        if options:
            yield options
        elif match["label"] and match["label"] != "评测":
            raise ValueError('指定的任务与 ProgramBench 目录不一致，请用 /catalog 查询完整任务 ID。')


def resolve(fields, catalog, *, requested=None, matched=None):
    options = None
    sources = []
    for label, text in fields:
        for ids in declarations(text, catalog):
            options = ids if options is None else options & ids
            if label not in sources:
                sources.append(label)
    if options is None:
        return requested or matched, sources
    for task in (requested, matched):
        if task:
            options &= {task}
    if not options:
        raise ValueError('工单、PR、评测请求或仓库中的任务信息不一致，请核对后只指定一个 ProgramBench 任务。')
    if len(options) != 1:
        raise ValueError('项目名称匹配多个 ProgramBench 任务，请在工单中写明完整编号，'
                         '或在本 PR 使用 /evaluate <任务 ID> 指定。可选任务为 ' + '、'.join(sorted(options)))
    return options.pop(), sources
