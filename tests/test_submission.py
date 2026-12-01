import io
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from verification.cli import pack_commit
from verification.source import normalize
from verification.submission import source_directory, stage_source

TASK = 'abishekvashok__cmatrix.5c082c6'
MAKE = b'notes: notes.c\n\t$(CC) notes.c -o notes\n'
SOURCE = b'int main(void) { return 0; }\n'


def tar_bytes(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz') as archive:
        for filename, contents in files.items():
            entry = tarfile.TarInfo(filename)
            entry.size = len(contents)
            archive.addfile(entry, io.BytesIO(contents))
    return output.getvalue()


class SubmissionTests(unittest.TestCase):
    def test_archive_preserves_existing_compile_script_in_solution(self):
        script = b'#!/bin/sh\ncc src/main.c -o executable\n'
        raw = tar_bytes({'repo/task/reference/executable': b'\x7fELFreference',
                         'repo/solution/compile.sh': script, 'repo/solution/src/main.c': SOURCE})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            meta = stage_source(raw, out, source_dir='solution')
            with tarfile.open(out / 'submission.tar.gz') as archive:
                self.assertEqual(['compile.sh', 'src/main.c'], archive.getnames())
                self.assertEqual(0o755, archive.getmember('compile.sh').mode)
                self.assertEqual(script, archive.extractfile('compile.sh').read())
        self.assertEqual('compile-script', meta['build_recipe'])

    def test_generates_compile_script_for_documented_make_target(self):
        raw = tar_bytes({'repo/Makefile': MAKE, 'repo/notes.c': SOURCE})
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / 'a', Path(tmp) / 'b'
            meta = stage_source(raw, a)
            other = stage_source(raw, b)
            with tarfile.open(a / 'submission.tar.gz') as archive:
                self.assertEqual({'notes.c', 'Makefile', 'compile.sh'}, set(archive.getnames()))
                self.assertEqual(0o755, archive.getmember('compile.sh').mode)
                script = archive.extractfile('compile.sh').read()
            self.assertIn(b'make -- notes', script)
            self.assertIn(b'cp -- notes executable', script)
            self.assertEqual(meta['submission_sha256'], other['submission_sha256'])

    def test_cmake_script_uses_official_builder_workspace(self):
        raw = tar_bytes({'repo/CMakeLists.txt': b'project(notes)\nadd_executable(notes notes.c)\n',
                         'repo/notes.c': SOURCE})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            stage_source(raw, out)
            with tarfile.open(out / 'submission.tar.gz') as archive:
                script = archive.extractfile('compile.sh').read()
            self.assertIn(b'/workspace/.ve-build/bin/notes', script)
            self.assertNotIn(b'/ve-source', script)

    def test_selected_archive_rejects_prebuilt_executable(self):
        raw = tar_bytes({'src/executable': b'\x7fELFnot-source', 'src/compile.sh': b'#!/bin/sh\n'})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                normalize(raw, Path(tmp) / 'out.tgz', repository_archive=True)

    def test_explicit_root_overrides_solution_discovery(self):
        self.assertIsNone(source_directory('.', lambda: self.fail('root was configured explicitly')))
        self.assertEqual('solution', source_directory(None, lambda: True))

    def test_host_cli_packs_committed_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            repo.mkdir()
            (repo / 'solution').mkdir()
            (repo / 'solution' / 'Makefile').write_bytes(MAKE)
            (repo / 'solution' / 'notes.c').write_bytes(SOURCE)

            def git(*args):
                return subprocess.run(['git', '-C', str(repo), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            git('init', '-q')
            git('add', 'solution')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Add the local source')
            head = git('rev-parse', 'HEAD')
            (repo / 'solution' / 'untracked.txt').write_text('discard this workspace change\n')
            out = root / 'pack'
            with patch('verification.cli.validate_submission', side_effect=lambda task, src, *_: src):
                result = pack_commit(TASK, repo, 'HEAD', None, root / 'data', out)
            self.assertEqual(head, result['commit'])
            with tarfile.open(out / 'submission.tar.gz') as archive:
                self.assertNotIn('untracked.txt', archive.getnames())


if __name__ == '__main__':
    unittest.main()
