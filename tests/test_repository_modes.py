import base64
import json
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from verification.probe_worker import file_state, normalize_diagnostics, normalize_workspace_paths
from verification.repository_boundaries import digit_and_text_boundaries
from verification.repository_generation import attach_long_operands, case_key, listed_subcommands, options_from, positional_choices
from verification.repository_toolchain import discover_module, module_build
from verification.sandbox import probe_many
from verification.suites import clean_case, trivial_outputs, validate_observation


class RepositoryModesTests(unittest.TestCase):
    def test_probe_retries_timed_out_batches_in_order(self):
        cases = [{'name': str(index)} for index in range(4)]

        def execute(*args, input, timeout):
            batch = json.loads(input)['cases']
            if len(batch) > 2:
                raise subprocess.TimeoutExpired('docker', timeout)
            return json.dumps([{'observed': row} for row in batch])

        with patch('verification.sandbox.docker', side_effect=execute) as run, \
                patch('verification.sandbox.cleanup'):
            self.assertEqual(probe_many('builder', '/executable', cases),
                             [{'observed': row} for row in cases])
        self.assertEqual(run.call_count, 3)

    def test_watched_line_count_distinguishes_appending_a_record(self):
        case = clean_case({'name': 'Append a record', 'category': 'Local history', 'argv': [],
                           'steps': [{'argv': ['log.csv']}], 'files': {'log.csv': 'header\nfirst\n'},
                           'watch': {'log.csv': 'lines'}}, binary_fixtures=True)
        baseline = trivial_outputs(case)['empty_success']['steps'][0]
        self.assertEqual(baseline['files'], {'log.csv': 'lines:2'})
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / 'log.csv').write_bytes(b'header\r\nfirst\r\nsecond\r\n')
            observed = file_state(workspace, 'log.csv', 'lines')
        self.assertEqual(observed, 'lines:3')
        validate_observation({**baseline, 'files': {'log.csv': observed}}, case['watch'])

    def test_discovers_locked_offline_builds(self):
        sources = {'go.mod': 'module example.org/tool\n', 'cmd/tool/main.go': 'package main\n'}
        go = discover_module(sources, sources.__getitem__)
        self.assertEqual(go['package'], './cmd/tool')
        self.assertIn('go build -cover -covermode=count', module_build(go, True))
        sources = {'Cargo.toml': '[package]\nname="tool"\n', 'Cargo.lock': '', 'src/main.rs': ''}
        rust = discover_module(sources, sources.__getitem__)
        self.assertIn('--locked --offline --release --bin tool', module_build(rust, False))
        self.assertIn('instrument-coverage', module_build(rust, True))
        sources['Cargo.toml'] += '\n[[bin]]\nname="renamed"\npath="src/main.rs"\n'
        self.assertEqual(discover_module(sources, sources.__getitem__)['target'], 'renamed')

    def test_documented_fractional_operands_and_unicode_spacing(self):
        options = options_from({'README': 'tool -H 0.6 file.txt'}, '  -H <SCALE>  Layout width', [])
        self.assertEqual(options['-H'][0], ('0.6',))
        cases = digit_and_text_boundaries(options)
        self.assertTrue(any(case.get('argv') == ['-H', '0.5'] for case in cases))
        self.assertTrue(any('\u2003' in case['steps'][1]['stdin'] for case in cases if 'steps' in case))

    def test_manpage_nested_numeric_choices_win_over_file_mentions(self):
        docs = {'tool.1': '.SH OPTIONS\n.TP\n.BI -I level\n.RS\n.TP\n.BR 3 " Report .bin location"\n'
                          '.TP\n.BR 5 " Report .bin formats"\n.RE\n'}
        self.assertEqual(options_from(docs, '', ['assets/example.bin'])['-I'], [('3',), ('5',), ('invalid',)])

    def test_attach_documented_operands_preserves_positional_flags(self):
        case = {'steps': [{'argv': ['--width', '-3', '--mode', 'html', '--', '--width', '10']}]}
        result = attach_long_operands(case, {'--width', '--mode'})
        self.assertEqual(result['steps'][0]['argv'], ['--width=-3', '--mode=html', '--', '--width', '10'])

    def test_go_diagnostics_keep_error_prefix_path_and_source_location(self):
        raw = b'[IMAGE ERROR] 2026/11/30 12:03:04 open image.png: missing\n2026/11/30 12:03:04.123456 main.go:8: failed\n'
        value = {'exit': 1, 'stderr': base64.b64encode(raw).decode()}
        seen = base64.b64decode(normalize_diagnostics(value, 'go_log_timestamp')['stderr'])
        self.assertEqual(seen, b'[IMAGE ERROR] open image.png: missing\nmain.go:8: failed\n')

    def test_rust_panic_diagnostics_keep_the_thread_and_source_location(self):
        raw = b"thread 'worker' (340) panicked at src/main.rs:17:5:\ncould not parse model (line 9)\n"
        observed = {'exit': 101, 'stderr': base64.b64encode(raw).decode()}
        result = normalize_diagnostics(observed, 'rust_panic_pid')
        self.assertEqual(base64.b64decode(result['stderr']),
                         b"thread 'worker' panicked at src/main.rs:17:5:\ncould not parse model (line 9)\n")

    def test_workspace_output_keeps_the_case_filename_and_other_paths(self):
        value = {'exit': 1, 'stdout': '', 'stderr': base64.b64encode(
            b'/tmp/probe-example/data.json: /tmp/probe-other/data.json /tmp/probe-example-copy').decode()}
        seen = normalize_workspace_paths(value, Path('/tmp/probe-example'))
        self.assertEqual(base64.b64decode(seen['stderr']),
                         b'<workspace>/data.json: /tmp/probe-other/data.json /tmp/probe-example-copy')

    def test_multiline_command_help_yields_positional_enum(self):
        root = 'Commands:\n  explain\n          Explain the output\n  help  Print this message\n\nOptions:\n'
        self.assertEqual(listed_subcommands(root), ['explain', 'help'])
        detail = 'Usage: tool explain <FORMAT>\n\nArguments:\n  <FORMAT>\n      [possible values: short, full]\n\nOptions:\n'
        self.assertEqual([case['argv'] for case in positional_choices(detail, ('explain',))],
                         [['explain', 'short'], ['explain', 'full'], ['explain', 'invalid']])

    def test_closed_stdout_is_a_per_step_observation(self):
        demo = {'name': 'Output consumer', 'category': 'stream', 'steps': [{'argv': [], 'stdin': 'test'}]}
        before = clean_case(demo, binary_fixtures=True)
        after = clean_case({**demo, 'steps': [{**demo['steps'][0], 'stdout': 'closed_pipe'}]}, binary_fixtures=True)
        self.assertNotEqual(case_key(before), case_key(after))
        with self.assertRaises(ValueError):
            clean_case({**demo, 'steps': [{'argv': [], 'stdout': 'file.txt'}]}, binary_fixtures=True)
        with self.assertRaises(ValueError):
            clean_case({**demo, 'steps': [{**demo['steps'][0], 'stdin_mode': 'terminal'}]}, binary_fixtures=True)
        with self.assertRaises(ValueError):
            clean_case({**demo, 'steps': [{'argv': [], 'stdin_mode': 'terminal'}]}, binary_fixtures=True)

    def test_extended_scenarios_are_rejected_before_execution(self):
        basic = {'name': 'basic', 'category': 'CLI', 'argv': [], 'stdin': 'hello'}
        for field in ('terminal', 'http_server', 'tcp_exchange', 'file_event', 'git_history',
                      'filesystem', 'loopback_http', 'terminal_graphics', 'fixed_epoch'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                clean_case({**basic, field: {}}, binary_fixtures=True)
