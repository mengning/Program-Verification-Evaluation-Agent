import gzip
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from verification.repository_generation import (build_command, case_key, continuation_inputs, discover,
                                                 listed_subcommands, literal_dispatch, observe_with_effects,
                                                 options_from, positional_examples)
from verification.probe_worker import execute
from verification.repository_inputs import documented_examples, script_examples, upstream_examples
from verification.suites import clean_case, input_bytes, trivial_outputs, validate_observation


class RepositoryGenerationTests(unittest.TestCase):
    def test_nested_build_uses_colocated_manual_and_real_makefile(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'source.tar.gz'
            with tarfile.open(archive, 'w:gz') as tar:
                for name, contents in {
                    'Makefile': b'all: test\n', 'tools/makefile': b'APP := render\n$(APP): cli.c\n',
                    'tools/render.1': b'usage: render [FILE]\n', 'tools/cli.c': b'int main(void) {return 0;}\n',
                }.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(contents)
                    tar.addfile(entry, io.BytesIO(contents))
            recipe, docs, _ = discover(archive)
        self.assertEqual({'kind': 'make-c', 'target': 'render', 'directories': {}, 'makefile': 'tools/makefile'}, recipe)
        self.assertIn('tools/render.1', docs)
        self.assertEqual('make -C tools -f makefile -- render && cp -- tools/render executable', build_command(recipe))
        self.assertIn('include makefile', build_command(recipe, coverage=True))

    def test_documented_command_restores_literal_inputs_without_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'source.tar.gz'
            with tarfile.open(archive, 'w:gz'):
                pass
            docs = {'README.md': '$ render convert input.csv.gz > output.txt\n'
                                 '$ render convert input.csv.gz ; unrelated\n'}
            [example] = documented_examples(archive, docs, 'render')
        self.assertEqual(['convert', 'input.csv.gz'], example['argv'])
        self.assertEqual({'input.csv.gz'}, set(example['files']))
        self.assertIn(b'name,value\n', gzip.decompress(input_bytes(example['files']['input.csv.gz'])))
        self.assertEqual('documentation', example['_provenance']['kind'])
        self.assertEqual(['convert', 'check'], listed_subcommands('Command: convert  Convert files\n'
                                                                '         check    Check files\n\n  no  Other text'))
        options = options_from({}, '  -m, --mode={fast|slow}  Choose a mode', [])
        self.assertEqual([('fast',), ('slow',), ('invalid',)], options['-m'])
        self.assertEqual(options['-m'], options['--mode'])

    def test_observed_side_effect_becomes_a_sealed_file_assertion(self):
        case = clean_case({'name': 'move', 'category': 'file', 'argv': ['data', 'copy'], 'files': {'data': 'bytes'}},
                          binary_fixtures=True)
        candidates = [case]
        origins = {case_key(case): {'kind': 'generated'}}

        def probe(image, executable, cases, *, find_effects=False):
            items = []
            for item in cases:
                observed = execute(executable, item, find_effects=find_effects)
                watch = observed.pop('discovered_watch', None)
                items.append({'observed': observed, **({'watch': watch} if watch else {})})
            return items

        with patch('verification.repository_generation.probe_many', side_effect=probe):
            [row] = observe_with_effects('image', '/bin/mv', candidates, origins)
        self.assertEqual({'data': 'content', 'copy': 'content'}, candidates[0]['watch'])
        observed = row['observed']['steps'][0]
        self.assertEqual('missing', observed['files']['data'])
        self.assertTrue(observed['files']['copy'].startswith('sha256:'))
        self.assertNotIn(row['observed'], trivial_outputs(candidates[0]).values())

    def test_literal_dispatch_and_synopsis_keep_positional_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'source.tar.gz'
            raw = b'int main(int argc, char **argv) { return strcmp(argv[1], "convert"); }\n'
            with tarfile.open(archive, 'w:gz') as tar:
                entry = tarfile.TarInfo('tool.c')
                entry.size = len(raw)
                tar.addfile(entry, io.BytesIO(raw))
            self.assertEqual(['convert'], literal_dispatch(archive, {'kind': 'make-c', 'target': 'tool'}))
        rows = positional_examples('Usage : tool convert <input.csv> <fraction>|<number> <output.csv>', ('convert',))
        self.assertEqual(1, len(rows))
        self.assertEqual(['convert', 'input.csv', '0.5', 'result.csv'], rows[0]['argv'])
        self.assertEqual({'input.csv'}, set(rows[0]['files']))
        rows = positional_examples('Usage : \n    tool [options] [input] [output]\n    -a  Switch', ())
        self.assertEqual([['input.txt'], ['input.txt', 'result.bin']], [row['argv'] for row in rows])

    def test_inline_programs_use_discovered_capabilities(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'source.tar.gz'
            with tarfile.open(archive, 'w:gz'):
                pass
            rows = script_examples(archive, {'README': 'print("example")'}, 'tool', '-e stat  execute string stat', [])
        self.assertEqual(['-e', 'print("example")'], rows[0]['argv'])
        self.assertEqual([('0',), ('1',)], options_from({}, '-e stat  execute string stat', [])['-e'][:2])

    def test_workflow_records_file_transitions_and_restored_content(self):
        case = clean_case({'name': 'move and restore', 'category': 'lifecycle', 'files': {'plain': 'data'},
                           'steps': [{'argv': ['plain', 'temporary']}, {'argv': ['temporary', 'plain']}],
                           'watch': {'plain': 'content', 'temporary': 'presence'}}, binary_fixtures=True)
        result = execute('/bin/mv', case)
        first, last = result['steps']
        self.assertEqual({'plain': 'missing', 'temporary': 'file'}, first['files'])
        self.assertEqual('missing', last['files']['temporary'])
        self.assertTrue(last['files']['plain'].startswith('sha256:'))
        validate_observation(first, case['watch'])
        validate_observation(last, case['watch'])
        self.assertNotIn(result, trivial_outputs(case).values())
        with self.assertRaises(ValueError):
            clean_case({**case, 'watch': {'../outside': 'content'}}, binary_fixtures=True)

    def test_upstream_single_cli_calls_and_binary_stdin_are_replayable(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'source.tar.gz'
            script = """
CLI="./render"
run_test "octets" "printf '\\261\\262' | $CLI -f tests/font"
run_test "needs shell" "$CLI -a ; touch marker"
"""
            with tarfile.open(archive, 'w:gz') as tar:
                for name, content in {'run-tests.sh': script.encode(), 'tests/font.bin': b'\x00\xff'}.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(content)
                    tar.addfile(entry, io.BytesIO(content))
            [case] = upstream_examples(archive, 'render')
        self.assertEqual(case.pop('_provenance')['path'], 'run-tests.sh')
        with self.assertRaises(ValueError):
            clean_case(case)
        cleaned = clean_case(case, binary_fixtures=True)
        self.assertEqual(b'\xb1\xb2', input_bytes(cleaned['stdin']))
        self.assertEqual(b'\x00\xff', input_bytes(cleaned['files']['tests/font.bin']))
        self.assertEqual('sbI=', trivial_outputs(cleaned)['echo_stdin']['stdout'])

    def test_one_file_parameter_can_be_resolved_from_a_manual_cross_reference(self):
        docs = {'render.1': '.SH DESCRIPTION\nControl files are identified by the suffix\n.B .ctl\n'
                             '.SH OPTIONS\n.TP\n.BI \\-C " controlfile"\nLoad a controlfile.\n'}
        aliases = {}
        values = options_from(docs, '', ['assets/map.ctl', 'assets/type.font'], file_operands=aliases)
        self.assertEqual({'-C': ['assets/map.ctl']}, aliases)
        self.assertIn(('map',), values['-C'])

    def test_recognizes_make_entrypoint_and_command_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'source.tar.gz'
            with tarfile.open(archive, 'w:gz') as tar:
                for name, text in {
                    'Makefile': '#DATA_DIR = assets\nhelper: helper.c\nrender: render.c\n',
                    'helper.c': '', 'render.c': '', 'assets/sample.font': '',
                    'render.1': '.SH OPTIONS\n.TP\n.BI \\-f " fontfile"\nRead a .font file.\n',
                }.items():
                    content = text.encode()
                    entry = tarfile.TarInfo(name)
                    entry.size = len(content)
                    tar.addfile(entry, io.BytesIO(content))
            recipe, docs, files = discover(archive)
        self.assertEqual(recipe, {'kind': 'make-c', 'target': 'render', 'directories': {'DATA_DIR': 'assets'}})
        self.assertIn('DATA_DIR=/ve-source/assets -- render', build_command(recipe))
        self.assertIn(('sample',), options_from(docs, '', files)['-f'])

    def test_binary_stdin_is_retained_during_argument_exploration(self):
        binary = {'base64': 'sbI='}
        case = {'argv': ['-d'], 'files': {}, 'stdin': binary, 'category': 'stream'}
        [suggestion] = continuation_inputs({'-t': [()]}, 0, [{'input': case}])
        self.assertEqual(['-t', '-d'], suggestion['argv'])
        self.assertEqual(binary, suggestion['stdin'])
