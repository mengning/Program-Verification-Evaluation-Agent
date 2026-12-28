from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from verification import candidate, catalog, issue, submission, task_reference
from test_submission import tar_bytes


GRON = 'tomnomnom__gron.88a6234'
FIGLET = 'cmatsuoka__figlet.202a0a8'
BASE, HEAD = 'c' * 40, 'b' * 40


class ReferenceTests(TestCase):
    def test_whole_catalog(self):
        counts = Counter(t.split('__', 1)[1].rsplit('.', 1)[0] for t in catalog.tasks())
        for task in catalog.tasks():
            name = task.split('__', 1)[1].rsplit('.', 1)[0]
            with self.subTest(task=task):
                for text in [f'对应 ProgramBench 任务 `{task}`。', f'编号为{task}。']:
                    self.assertEqual(task_reference.resolve([('issue', text)], candidate.TREES), (task, ['issue']))
                if counts[name] == 1:
                    text = 'ProgramBench 任务：' + name.upper()
                    self.assertEqual(task_reference.resolve([('pr', text)], candidate.TREES), (task, ['pr']))

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / 'run-7'
        self.out.mkdir()
        self.repo = Mock(name='demo')
        self.repo.name = 'demo/repo'
        self.repo.api.side_effect = self.api
        self.repo.file.return_value = None
        self.repo.is_directory.side_effect = lambda path, rev: path == 'solution'
        self.repo.source_archive.side_effect = lambda rev, **kw: tar_bytes(
            {'root/README.md': b'hello'} if rev == BASE else
            {'root/solution/compile.sh': b'#!/bin/sh\necho hi', 'root/solution/main.py': b'print("demo")'})
        self.goal = '根据规格实现命令行程序。'
        self.description = '处理 #1'
        self.base = BASE

    def api(self, url, **kwargs):
        if url == '/pulls/2':
            return dict(state='open', head=dict(repo=dict(full_name=self.repo.name), sha=HEAD),
                        base=dict(sha=self.base), title='实现功能', body=self.description)
        if url == '/issues/1':
            return dict(number=1, title='命令行程序', body=self.goal)
        if url.startswith('/pulls/2/files?'):
            return [dict(filename='solution/compile.sh'), dict(filename='solution/main.py')]
        raise AssertionError(url)

    def plan(self, text='帮我评测当前合并请求。', **kw):
        body = dict(source_event='pull_request_comment', pull_request=dict(number=2),
                    task=dict(version='agent-task/v1', instruction=text, repository=dict(base_revision=HEAD)))
        action, args = issue.issue_command(body)
        return issue.resolve_plan(action, args, self.repo, 2, body, self.out, 7, **kw)

    def test_issue_only_no_import_or_manifest(self):
        for text, expected in [('ProgramBench 任务 ID 为 ' + GRON + '。', GRON),
                               ('ProgramBench 任务：FIGlet。', FIGLET), ('工作目标 ' + GRON, GRON)]:
            self.goal = text
            plan = self.plan()
            self.assertEqual((plan['action'], plan['task'], plan['task_sources']), ('evaluate', expected, ['issue']))
            self.assertEqual((plan['commit'], plan['linked_issue'], plan['source_dir']), (HEAD, 1, 'solution'))
            self.assertNotIn('upstream_commit', plan)
        self.repo.file.reset_mock()
        submission.stage_repository(self.repo, plan, self.out, reuse_archive=True)
        self.repo.file.assert_not_called()

    def test_pr_or_request(self):
        self.description = f'处理 #1\n{GRON}'
        self.assertEqual(self.plan()['task_sources'], ['pr'])
        self.description = '处理 #1'
        self.assertEqual(self.plan('请评测当前 PR，ProgramBench 任务为 gron。')['task_sources'], ['request'])
        self.goal = f'> ProgramBench 任务：FIGlet\nProgramBench 任务：gron'
        self.assertEqual(self.plan()['task'], GRON)

    def test_conflicts_and_unknown(self):
        self.goal = 'ProgramBench 任务：FIGlet'
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan('/evaluate ' + GRON)
        self.description += '\n' + GRON
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan()
        self.description = '处理 #1'
        self.base = candidate.TREES[GRON]['commit']
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan()
        for invalid in ['ProgramBench 任务：FIGlett', 'tomnomnom__gron.0000000']:
            self.goal = invalid
            with self.assertRaisesRegex(ValueError, '不一致'):
                self.plan()

    def test_ambiguous_name_requires_matching_id(self):
        self.goal = 'ProgramBench 任务 bat'
        with self.assertRaisesRegex(ValueError, '多个'):
            self.plan()
        exact = 'sharkdp__bat.f822bd0'
        self.assertEqual(self.plan('/evaluate ' + exact)['task'], exact)
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan('/evaluate ' + GRON)

    def test_legacy_manifest_must_agree_with_issue(self):
        self.repo.file.return_value = b'{"schema_version":1,"task_id":"tomnomnom__gron.88a6234"}'
        self.assertEqual(self.plan()['task'], GRON)
        self.goal = 'ProgramBench 任务：FIGlet'
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.plan()

    def test_no_implicit_guess_or_fallback_to_other_suite(self):
        self.goal = '修复 loop 服务向 gron 输出日志的错误，保持行为兼容。'
        self.assertEqual(self.plan()['action'], 'project')
        history = Mock()
        with self.assertRaisesRegex(ValueError, 'ProgramBench'):
            self.plan('请运行官方评测', recover=history)
        history.assert_not_called()
        self.goal = '请按 ProgramBench 的要求实现。'
        with self.assertRaisesRegex(ValueError, 'ProgramBench'):
            self.plan(recover=history)
        history.assert_not_called()
