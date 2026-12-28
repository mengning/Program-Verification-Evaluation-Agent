"""Preserve build inputs, then keep candidate tests out of official collection."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase

from verification.official import ISOLATE_CANDIDATE_TESTS


class TestCollectionBoundary(TestCase):
    def test_only_candidate_modules_leave_the_compiled_workspace(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            work = root / 'workspace'
            work.mkdir()
            temp = root / 'temp'
            temp.mkdir()
            candidate = ['tests/test_example.py', 'test/sub folder/feature_test.py', 'tests/conftest.py']
            keep = ['tests/data.bin', 'tests/helper.py', 'src/test_support.py', 'executable']
            for rel in candidate + keep:
                path = work / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(rel)
            (root / 'test_outside.py').write_text('outside')
            (work / 'tests' / 'external').symlink_to(root, target_is_directory=True)
            result = subprocess.run(['sh', '-ec', ISOLATE_CANDIDATE_TESTS], cwd=work, check=True,
                                    env={**os.environ, 'TMPDIR': str(temp)}, capture_output=True, text=True)
            self.assertIn('modules: 3', result.stdout)
            destination, = temp.iterdir()
            for rel in candidate:
                self.assertFalse((work / rel).exists())
                self.assertEqual((destination / rel).read_text(), rel)
            for rel in keep:
                self.assertEqual((work / rel).read_text(), rel)
            self.assertEqual((root / 'test_outside.py').read_text(), 'outside')
            # The SDK overlays the official tests afterwards, without any
            # persistent pytest exclusions or changes to the branch archive.
            same_path = work / candidate[0]
            same_path.write_text('def test_official(): pass')
            self.assertEqual(list((work / 'tests').glob('test_*.py')), [same_path])

    def test_no_test_tree_does_not_require_python_or_create_files(self):
        with TemporaryDirectory() as folder:
            subprocess.run(['/bin/sh', '-ec', ISOLATE_CANDIDATE_TESTS], cwd=folder,
                           env={'PATH': '/absent'}, check=True)
            self.assertEqual(list(Path(folder).iterdir()), [])
