import base64
import gzip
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
from zipfile import ZipFile

from verification import runtime
from verification.issue import ROUND_LIMIT, command, issue_command, resolve_plan, resolve_source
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


def native_pr_event(instruction):
    event = native_event(instruction)
    body = event['body']
    body.update(source_event='pull_request_comment', pull_request={'number': 9})
    body['issue']['number'] = 9
    body['runtime_task']['source']['issue_number'] = 9
    body['runtime_task']['repository']['base_revision'] = SOLVED
    return event


class IssueTests(unittest.TestCase):
    def test_natural_reevaluation_uses_official_evaluate(self):
        action, _ = issue_command(native_event('帮我复评修复后的源码')['body'])
        self.assertEqual('evaluate', action)

    def test_natural_evaluation_can_report_generated_suite_differences(self):
        repo = repository()
        event = native_event('帮我评测')
        summary = {'kind': 'generated_cli_replay', 'status': 'scored', 'suite_id': 'locked-suite',
                   'passed': 0, 'total': 1, 'cases': [{'id': 'one', 'status': 'failed',
                   'name': 'count a line', 'category': 'input', 'actual': {'exit': 0, 'stdout': 'Mgo=', 'stderr': ''}}]}
        suite = {'cases': [{'id': 'one', 'input': {'argv': ['-n']},
                            'expected': {'exit': 0, 'stdout': 'MQo=', 'stderr': ''}}]}
        plan = {'action': 'replay', 'prior': 'run-12', 'commit': SOLVED}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'VE_STATE_DIR': tmp}),
              patch('verification.runtime.resolve_plan', return_value=plan),
              patch('verification.runtime.execute', return_value=summary),
              patch('verification.runtime.load_suite', return_value=(suite, {}))):
            result = runtime.handle(event, event['body'], (repo, 7, 1, 'evaluate-agent'))
            path = next(Path(tmp).rglob('failure-analysis.json'))
            analysis = json.loads(path.read_text())
            self.assertEqual('generated-cli-failure-analysis/v1', analysis['schema'])
            self.assertEqual(SOLVED, analysis['candidate_commit'])
            self.assertEqual('locked-suite', analysis['suite_id'])
            self.assertEqual('output', analysis['groups'][0]['id'])
            self.assertIn('期望 b\'1\\n\'，实际 b\'2\\n\'', analysis['failed_tests'][0]['message'])
            self.assertTrue(path.with_suffix('.zip').is_file())
            self.assertIn('0/1', result['summary'])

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

    def test_plain_pr_is_scored_and_replied_to_without_a_solver_marker(self):
        repo = repository()
        pull = {'state': 'open', 'head': {'sha': SOLVED, 'repo': {'full_name': NAME}, 'ref': 'feature/cli'},
                'base': {'sha': HEAD}}
        repo.api.return_value = pull
        repo.file.side_effect = lambda path, ref, **_: (json.dumps({'schema_version': 1, 'task_id': TASK,
                'solution_dir': '.'}).encode() if path == 'task/manifest.json' and ref == HEAD else None)
        repo.reply.return_value = 21
        event = native_pr_event('帮我评测当前 PR')
        summary = {'status': 'scored', 'kind': 'programbench_evaluation', 'passed': 1, 'total': 1,
                   'task': TASK, 'test_revision': runtime.LOCK['test_revision']}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, {'DEVSTAR_AGENT_SCOPE_REPO_ID': '7', 'VE_STATE_DIR': tmp}),
              patch.object(runtime.RUNTIME, 'platform_url', return_value=BASE),
              patch('verification.runtime.Repository', return_value=repo),
              patch('verification.runtime.execute', return_value=summary) as execute,
              patch.object(runtime.RUNTIME, 'ack') as ack):
            runtime.complete_event(event)
            plan = execute.call_args.args[1]
            self.assertEqual({'action': 'evaluate', 'task': TASK, 'task_commit': HEAD, 'commit': SOLVED,
                              'pull_request': 9, 'source_dir': None, 'prior': None, 'rounds': ROUND_LIMIT}, plan)
            repo.api.assert_called_once_with('/pulls/9')
            repo.file.assert_called_once_with('task/manifest.json', HEAD, optional=True, limit=65536)
            self.assertEqual(9, repo.reply.call_args.args[0])
            result = ack.call_args.args[1]
            self.assertEqual(21, result['result_comment_id'])
            self.assertEqual(9, result['report']['pr_number'])
            self.assertIn('被测 PR #9', result['message'])

    def test_pr_request_rejects_a_changed_head_or_a_fork(self):
        repo = repository()
        head = {'sha': OTHER, 'repo': {'full_name': NAME}}
        repo.api.return_value = {'state': 'open', 'head': head, 'base': {'sha': HEAD}}
        body = native_pr_event('帮我评测当前 PR')['body']
        with self.assertRaisesRegex(ValueError, 'PR 头提交与请求不一致'):
            resolve_source(repo, 9, body, requested_task=TASK, find_delivery=True)
        head.update(sha=SOLVED, repo={'full_name': 'outside/fork'})
        with self.assertRaisesRegex(ValueError, '评测需要同仓'):
            resolve_source(repo, 9, body, requested_task=TASK, find_delivery=True)

    def test_incomplete_evaluation_attaches_available_worker_logs_without_junit(self):
        repo = repository()
        event = native_pr_event('帮我评测当前 PR')
        summary = {'status': 'incomplete', 'kind': 'programbench_evaluation', 'passed': 0, 'total': 1,
                   'missing': ['branch/case'], 'task': TASK, 'test_revision': runtime.LOCK['test_revision']}
        plan = {'action': 'evaluate', 'task': TASK, 'commit': SOLVED, 'pull_request': 9}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'VE_STATE_DIR': tmp}),
              patch('verification.runtime.resolve_plan', return_value=plan),
              patch('verification.runtime.execute', return_value=summary)):
            out = runtime.event_directory(7, 9, 40)
            out.mkdir(parents=True)
            (out / 'console.log').write_text('worker stopped before creating JUnit\n')
            (out / 'evaluation.json.gz').write_bytes(gzip.compress(b'{"log":[]}'))
            report = runtime.handle(event, event['body'], (repo, 7, 9, 'evaluate-agent'))
            with ZipFile(out / 'failure-analysis.zip') as archive:
                self.assertEqual(b'worker stopped before creating JUnit\n', archive.read('logs/console.log'))
                self.assertIn('logs/evaluation.json.gz', archive.namelist())
                self.assertFalse(any(name.startswith('junit/') for name in archive.namelist()))
            self.assertIn('构建和运行日志', runtime.issue_result(out, report['summary']))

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

    def test_source_only_issue_uses_the_delivered_open_pr_head_and_image(self):
        repo = repository()
        image = 'programbench/example@sha256:' + 'd' * 64
        delivery = {'schema_version': 1, 'task': TASK, 'task_commit': HEAD,
                    'source_dir': 'solution', 'task_image': image}
        repo.file.side_effect = lambda path, ref, **_: (json.dumps(delivery).encode()
            if path == 'candidate.json' and ref in (SOLVED, OTHER) else None)
        body = f'[源码 PR #3](https://public.example/{NAME}/pulls/3) · {SOLVER_LINK}\n\n<!-- dsh-result:18 -->'
        comments = [{'id': 18, 'body': body, 'user': {'restricted': True, 'active': False}},
                    {'id': 19, 'body': body.replace(SOLVED, OTHER), 'user': {'active': True}}]
        pr = {'state': 'open', 'head': {'sha': SOLVED, 'repo': {'full_name': NAME},
                                        'ref': 'solver/dsh-issue-1-event-18'}}
        repo.api.side_effect = lambda path: pr if path == '/pulls/3' else comments
        plan = resolve_source(repo, 1, comment('@evaluate-agent 帮我评测'), find_delivery=True)
        self.assertEqual({'task': TASK, 'task_commit': HEAD, 'commit': SOLVED,
                          'source_dir': 'solution', 'task_image': image}, plan)
        pr['head']['sha'] = OTHER
        with self.assertRaisesRegex(ValueError, '与当前 PR 不一致'):
            resolve_source(repo, 1, comment('@evaluate-agent 帮我评测'), find_delivery=True)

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
        branch = '0123456789ab'
        case_id = branch + '/tests.example.test_output'
        junit = gzip.compress(b'<testsuite><testcase><failure>Complete failure traceback</failure></testcase></testsuite>')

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
            (out / 'summary.json').write_text(json.dumps({
                'status': 'scored', 'passed': 7, 'total': 8, 'task': TASK,
                'test_revision': runtime.LOCK['test_revision'],
                'failed_tests': [{'id': case_id, 'status': 'failure', 'message': 'assert b"one" in stdout'}],
            }))
            (out / 'report.md').write_text('Local score')
            (out / 'junit').mkdir()
            (out / 'junit' / (branch + '.xml.gz')).write_bytes(junit)
            (out / 'junit' / '123456789abc.xml.gz').write_bytes(gzip.compress(b'<testsuite/>'))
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
                report = next(Path(tmp).rglob('failure-analysis.json'))
                analysis = json.loads(report.read_text())
                self.assertEqual(SOLVED, analysis['candidate_commit'])
                self.assertEqual(case_id, analysis['failed_tests'][0]['id'])
                bundle = report.with_suffix('.zip')
                with ZipFile(bundle) as attachment:
                    name = f'junit/{branch}.xml.gz'
                    self.assertEqual({'failure-analysis.md', 'failure-analysis.json', name}, set(attachment.namelist()))
                    self.assertEqual(junit, attachment.read(name))
                details = runtime.issue_result(report.parent, one['summary'])
                self.assertIn('未通过用例分析', details)
                marker = next(line for line in details.splitlines() if line.startswith('<!-- evaluate-feedback/v1 '))
                feedback = json.loads(base64.b64decode(marker.split()[2]))
                self.assertEqual({'sha256': hashlib.sha256(bundle.read_bytes()).hexdigest(), 'branches': [branch]},
                                 feedback['junit_attachment'])
                self.assertNotIn('Complete failure traceback', details)
                self.assertNotIn('本地运行目录', details)
                self.assertLess(len(one['summary'].encode()), runtime.NATIVE_MESSAGE_BYTES)
        self.assertEqual('scored', one['status'])
        self.assertIn('7/8', one['summary'])
        repo.source_archive.assert_called_once_with(SOLVED)


if __name__ == '__main__':
    unittest.main()
