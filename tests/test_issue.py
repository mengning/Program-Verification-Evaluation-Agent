import hashlib
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from verification import runtime
from verification.issue import command, issue_command, resolve_plan, resolve_source
from verification.repository import Repository
from test_submission import MAKE, SOURCE, TASK, tar_bytes

HEAD = 'a' * 40
SOLVED = 'b' * 40
OTHER = 'c' * 40
BASE = 'http://devstar.example'
NAME = 'local/project'
SOLVER_LINK = f'[{NAME} source]({BASE}/{NAME}/src/commit/{SOLVED}/solution)'


def comment(message, number=20):
    return {'source': 'issue_comment', 'comment': {'id': number, 'body': message},
            'issue': {'number': 1, 'body': 'Evaluate the implemented candidate.'}}


def repository():
    repo = Mock()
    repo.platform = BASE
    repo.name = NAME
    repo.default_head.return_value = HEAD
    repo.api.return_value = []
    return repo


def native_event(instruction, *, comment_text='请评测当前代码'):
    delivery = 'agent-native-7-1-20-r1'
    body = comment(comment_text)
    body.update(source='agent_command', source_event='issue_comment',
                task={'version': 'agent-task/v1', 'instruction': instruction},
                runtime_task={'version': 'agent-events/v1', 'phase': 'native',
                              'task_id': delivery, 'context_sha256': 'd' * 64,
                              'repository': {'id': 7, 'full_name': NAME, 'base_revision': HEAD},
                              'source': {'issue_number': 1, 'comment_id': 20}})
    return {'event_id': 40, 'delivery_id': delivery, 'event': 'agent_command', 'body': body,
            'repository': {'id': 7, 'full_name': NAME},
            'credentials': {'service_account': {'token': 'event-token', 'username': 'evaluation-bot'}}}


class IssueTests(unittest.TestCase):
    def setUp(self):
        # Request-resolution tests use synthetic task identities without the optional SDK.
        catalog = patch('verification.catalog.official_instances', return_value={TASK: {}, 'tomnomnom__gron.88a6234': {}})
        catalog.start()
        self.addCleanup(catalog.stop)

    def test_plain_requests_and_optional_arguments(self):
        self.assertEqual('evaluate', issue_command(comment('@evaluate-agent 帮我评测'))[0])
        self.assertEqual('evaluate', issue_command(comment('@evaluate-agent 请帮我评测源码'))[0])
        self.assertEqual('evaluate', issue_command(comment('@evaluate-agent 评测一下当前代码'))[0])
        self.assertEqual('generate', issue_command(comment('@evaluate-agent 生成测试用例'))[0])
        self.assertTrue(issue_command(comment('@evaluate-agent 继续迭代'))[1]['continue'])
        self.assertEqual('replay', issue_command(comment('@evaluate-agent 用生成用例复测'))[0])
        self.assertEqual(('evaluate', {'task': TASK, 'commit': SOLVED}),
                         command(f'/evaluate {TASK} --commit {SOLVED}'))
        with self.assertRaises(ValueError):
            issue_command(comment('@evaluate-agent 上次评测的结果在哪里？'))
        with self.assertRaises(ValueError):
            issue_command({**comment('@evaluate-agent 帮我评测'), 'sender': {'is_bot': True}})

    def test_planner_uses_task_instruction_without_mention(self):
        event = native_event('用生成的用例复测', comment_text='@evaluate-agent /evaluate')
        self.assertEqual('replay', issue_command(event['body'])[0])
        event['body']['task']['instruction'] = '/evaluate --commit ' + SOLVED
        self.assertEqual(('evaluate', {'task': None, 'commit': SOLVED}), issue_command(event['body']))

    def test_native_task_keeps_the_dispatch_baseline(self):
        repo = repository()
        repo.file.return_value = None
        repo.is_directory.return_value = False
        repo.default_head.return_value = OTHER
        body = native_event('帮我评测')['body']
        plan = resolve_source(repo, 1, body)
        self.assertEqual(HEAD, plan['commit'])
        repo.default_head.assert_not_called()

    def test_native_reply_survives_lost_post_and_ack_responses(self):
        repo = Repository(BASE, NAME, 'event-token')
        replies = [{'id': 21, 'body': '<!-- evaluate-agent:event:40 -->', 'user': {'login': 'requester'}}]

        def api(path, *, payload=None):
            if payload is None:
                return replies
            replies.append({'id': 22, 'body': payload['body'] + '\n\n附加分析。',
                            'user': {'login': 'evaluation-bot'}})
            raise OSError('reply was posted before the connection closed')

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'DEVSTAR_AGENT_SCOPE_REPO_ID': '7', 'VE_STATE_DIR': tmp}):
            event = native_event('/status')
            with (patch.object(runtime.RUNTIME, 'platform_url', return_value=BASE),
                  patch('verification.runtime.Repository', return_value=repo),
                  patch.object(repo, 'api', side_effect=api),
                  patch.object(runtime.RUNTIME, 'ack', side_effect=[OSError('ack timeout'), None]) as ack):
                with self.assertRaisesRegex(OSError, 'connection closed'):
                    runtime.complete_event(event)
                with self.assertRaisesRegex(OSError, 'ack timeout'):
                    runtime.complete_event(event)
                runtime.complete_event(event)
            self.assertEqual(2, len(replies))
            self.assertEqual(2, ack.call_count)
            result = ack.call_args.args[1]
            self.assertEqual(22, result['result_comment_id'])
            self.assertEqual('agent-events/v1', result['version'])
            self.assertEqual(event['delivery_id'], result['task_id'])
            self.assertEqual('completed', result['status'])
            self.assertIn('Evaluate Agent 在线', result['message'])

    def test_native_reply_is_bound_to_the_event_issue(self):
        event = native_event('/status')
        event['body']['runtime_task']['source']['issue_number'] = 2
        with patch.dict(os.environ, {'DEVSTAR_AGENT_SCOPE_REPO_ID': '7'}):
            with (patch.object(runtime.RUNTIME, 'platform_url', return_value=BASE),
                  patch('verification.runtime.Repository', return_value=repository()) as repo,
                  patch.object(runtime.RUNTIME, 'fail') as fail,
                  patch.object(runtime.RUNTIME, 'ack') as ack):
                runtime.complete_event(event)
                self.assertEqual(40, fail.call_args.args[0])
                repo.return_value.reply.assert_not_called()
                ack.assert_not_called()

    def test_register_advertises_the_native_task_contract(self):
        with (patch.dict(os.environ, {'DEVSTAR_AGENT_SCOPE_REPO_ID': '7'}),
              patch.object(runtime.RUNTIME, 'register') as register):
            runtime.register()
        request = register.call_args.args[0]
        self.assertEqual('agent-task/v1', request['task_contract'])
        self.assertEqual('one-shot', request['execution_mode'])
        self.assertIn('native-results/v1', request['runtime_features'])
        self.assertNotIn('commands', request['agent_card'])

    def test_only_same_repo_commit_links_can_select_a_candidate(self):
        repo = repository()
        repo.file.return_value = None
        repo.is_directory.return_value = False
        text = f'@evaluate-agent 帮我评测\nhttp://elsewhere.example/{NAME}/src/commit/{OTHER}/solution'
        plan = resolve_source(repo, 1, comment(text), find_delivery=True)
        self.assertEqual(HEAD, plan['commit'])
        direct = resolve_source(repo, 1, comment(f'@evaluate-agent 帮我评测\n{SOLVER_LINK}'), find_delivery=True)
        self.assertEqual(SOLVED, direct['commit'])
        with self.assertRaisesRegex(ValueError, '多个源码提交'):
            resolve_source(repo, 1, comment(f'{SOLVER_LINK} {BASE}/{NAME}/commit/{OTHER}'), find_delivery=True)

    def test_task_id_conflict_is_rejected(self):
        repo = repository()
        repo.file.side_effect = lambda path, *_a, **_kw: (
            json.dumps({'schema_version': 1, 'task_id': TASK}).encode() if path == 'task/manifest.json' else None)
        with self.assertRaisesRegex(ValueError, '任务 ID 不一致'):
            resolve_source(repo, 1, comment('@evaluate-agent 帮我评测'),
                           requested_task='tomnomnom__gron.88a6234', find_delivery=True)

    def test_generic_evaluate_replays_latest_admitted_issue_suite(self):
        repo = repository()
        repo.file.return_value = None
        repo.is_directory.return_value = False
        with tempfile.TemporaryDirectory() as tmp:
            issue = Path(tmp)
            prior = issue / 'run-8'
            prior.mkdir()
            for name, raw in {'suite.json': '{}', 'evaluation-spec.json': '{}',
                             'reply.json': '{"kind":"repository_campaign","status":"admitted"}',
                             'plan.json': '{"source_dir":null}'}.items():
                (prior / name).write_text(raw)
            plan = resolve_plan('evaluate', {}, repo, 1, comment('@evaluate-agent 请评测'),
                                issue / 'run-9', 9)
        self.assertEqual(('replay', 'run-8', HEAD), (plan['action'], plan['prior'], plan['commit']))

    def test_natural_evaluate_stages_solver_source_pins_it_and_scores_once(self):
        repo = repository()
        repo.api.return_value = [{'id': 19, 'body': SOLVER_LINK},
                                 {'id': 21, 'body': SOLVER_LINK.replace(SOLVED, OTHER)}]

        def file(path, ref, **_options):
            if path == 'candidate.json' and ref == SOLVED:
                return json.dumps({'schema_version': 1, 'task': TASK, 'task_commit': HEAD,
                                   'source_dir': 'solution'}).encode()
            if (path, ref) == ('task/manifest.json', HEAD):
                return json.dumps({'schema_version': 1, 'task_id': TASK, 'solution_dir': 'solution'}).encode()
            return None

        repo.file.side_effect = file
        repo.source_archive.return_value = tar_bytes({
            'repo/task/reference/executable': b'\x7fELFreference', 'repo/solution/Makefile': MAKE,
            'repo/solution/notes.c': SOURCE})
        event = {'event_id': 40, 'repository': {'full_name': NAME, 'id': 7},
                 'body': comment('@evaluate-agent 帮我评测'),
                 'credentials': {'service_account': {'token': 'repository-test-token'}}}

        def worker(argv, *, env, **_options):
            self.assertEqual([sys.executable, '-m', 'verification.worker'], argv[:3])
            self.assertNotIn('DEVSTAR_TOKEN', env)
            self.assertNotIn('GITEA__TOKEN', env)
            out = Path(argv[3])
            job = json.loads((out / 'job.json').read_bytes())
            self.assertEqual(TASK, job['task'])
            self.assertEqual(SOLVED, job['source']['commit'])
            archive = Path(job['archive'])
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), job['source']['submission_sha256'])
            with tarfile.open(archive) as bundle:
                self.assertEqual({'compile.sh', 'Makefile', 'notes.c'}, set(bundle.getnames()))
            (out / 'summary.json').write_text('{"status":"scored","passed":7,"total":8}')
            (out / 'report.md').write_text('Local score')
            return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'DEVSTAR_AGENT_SCOPE_REPO_ID': '7', 'VE_STATE_DIR': tmp,
                'DEVSTAR_TOKEN': 'instance-test-token', 'GITEA__TOKEN': 'other-test-token'}):
            with (patch.object(runtime.RUNTIME, 'platform_url', return_value=BASE),
                  patch('verification.runtime.Repository', return_value=repo),
                  patch('verification.runtime.subprocess.run', side_effect=worker) as execute,
                  patch('verification.runtime.docker', return_value=b''),
                  patch('verification.runtime.prepare_official') as prepare):
                one = runtime.handle(event)
                repo.default_head.return_value = OTHER
                two = runtime.handle(event)
                self.assertEqual(one, two)
                self.assertEqual(1, execute.call_count)
                self.assertEqual(1, prepare.call_count)
                self.assertEqual(TASK, prepare.call_args.args[0])
        self.assertEqual('scored', one['status'])
        self.assertIn('7/8', one['summary'])
        repo.source_archive.assert_called_once_with(SOLVED)


if __name__ == '__main__':
    unittest.main()
