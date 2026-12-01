import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from verification import catalog


TASK = 'example__cli.abcdef0'
BRANCH = '0123456789ab'
PAYLOAD = b'official archive fixture'


class CatalogTests(unittest.TestCase):
    def setUp(self):
        instance = {'instance_id': TASK, 'image_name': 'programbench/example_1776_cli.abcdef0',
                    'branches': {BRANCH: {'tests': ['test_ok', 'test_skip'],
                                         'ignored_tests': [{'name': 'test_skip'}]},
                                 'abcdef012345': {'ignored': True, 'tests': ['test_ignored']}}}
        loader = patch('verification.catalog.official_instances', return_value={TASK: instance})
        loader.start()
        self.addCleanup(loader.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.entry = catalog.lookup(TASK)[0]
        self.expected = {'size': len(PAYLOAD), 'sha256': hashlib.sha256(PAYLOAD).hexdigest()}
        self.hub = ModuleType('huggingface_hub')
        self.hub.RepoFile = SimpleNamespace
        file = SimpleNamespace(path=f'{TASK}/tests/{BRANCH}.tar.gz', size=len(PAYLOAD),
                               lfs=SimpleNamespace(size=len(PAYLOAD), sha256=self.expected['sha256']))
        self.api = Mock()
        self.api.get_paths_info.return_value = [file]
        self.hub.HfApi = Mock(return_value=self.api)
        self.hub.hf_hub_download = Mock()
        modules = patch.dict(sys.modules, {'huggingface_hub': self.hub})
        modules.start()
        self.addCleanup(modules.stop)

    def write_archive(self, payload=PAYLOAD):
        path = self.data / 'blobs' / TASK / 'tests' / (BRANCH + '.tar.gz')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def test_sdk_task_resolution_preserves_active_and_ignored_tests(self):
        entry, _, expected = catalog.lookup(TASK)
        self.assertEqual(entry['branches'], [BRANCH])
        self.assertEqual(entry['tests'], 1)
        self.assertEqual(expected, {f'{BRANCH}/test_ok'})
        self.assertEqual(catalog.tasks(), {TASK: entry})
        with self.assertRaises(ValueError):
            catalog.lookup('../outside')

    def test_existing_archive_is_verified_against_snapshot_and_reused(self):
        self.write_archive()
        directory = catalog.prepare_blobs(self.data, TASK)
        self.api.get_paths_info.assert_called_once_with(catalog.LOCK['test_repository'],
            [f'{TASK}/tests/{BRANCH}.tar.gz'], repo_type='dataset', revision=catalog.LOCK['test_revision'])
        self.hub.hf_hub_download.assert_not_called()
        self.assertEqual(catalog.test_blobs(self.data, TASK), directory)
        self.assertEqual(catalog.prepare_blobs(self.data, TASK, cache_only=True), directory)
        self.assertEqual(self.api.get_paths_info.call_count, 1)

    def test_cache_only_requires_trusted_metadata_even_with_existing_archives(self):
        self.write_archive()
        with self.assertRaisesRegex(ValueError, 'online prepare'):
            catalog.prepare_blobs(self.data, TASK, cache_only=True)
        self.hub.HfApi.assert_not_called()
        self.hub.hf_hub_download.assert_not_called()

    def test_missing_snapshot_branch_cannot_be_admitted(self):
        self.api.get_paths_info.return_value = []
        with self.assertRaises(ValueError):
            catalog.task_metadata(self.data, TASK, prepare=True)
        self.assertFalse(catalog.metadata_path(self.data, TASK).exists())

    def test_corrupt_download_is_not_published_and_retry_can_succeed(self):
        source = self.data / 'download.tar.gz'
        source.write_bytes(b'x' * len(PAYLOAD))
        self.hub.hf_hub_download.return_value = str(source)
        with self.assertRaisesRegex(ValueError, 'checksum'):
            catalog.prepare_blobs(self.data, TASK)
        target = self.data / 'blobs' / TASK / 'tests' / (BRANCH + '.tar.gz')
        self.assertFalse(target.exists())
        source.write_bytes(PAYLOAD)
        catalog.prepare_blobs(self.data, TASK)
        self.assertEqual(target.read_bytes(), PAYLOAD)
        target.write_bytes(b'x' * len(PAYLOAD))
        with self.assertRaisesRegex(ValueError, 'invalid official test bundle'):
            catalog.test_blobs(self.data, TASK)

    def test_cache_binding_rejects_wrong_snapshot_and_refreshes_online(self):
        catalog.task_metadata(self.data, TASK, prepare=True)
        path = catalog.metadata_path(self.data, TASK)
        record = json.loads(path.read_text())
        record['source']['test_revision'] = '0' * 40
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, 'Invalid cached'):
            catalog.task_metadata(self.data, TASK, cache_only=True)
        self.assertEqual(self.api.get_paths_info.call_count, 1)
        restored = catalog.task_metadata(self.data, TASK, prepare=True)
        self.assertEqual(restored['source'], catalog.LOCK)
        self.assertEqual(self.api.get_paths_info.call_count, 2)

    def test_non_lfs_files_use_git_blob_header_for_checksum(self):
        file = self.api.get_paths_info.return_value[0]
        file.lfs = None
        file.blob_id = hashlib.sha1(f'blob {len(PAYLOAD)}\0'.encode() + PAYLOAD).hexdigest()
        self.write_archive()
        catalog.prepare_blobs(self.data, TASK)
        record = catalog.task_metadata(self.data, TASK)
        self.assertEqual(record['archives'][BRANCH]['git_blob_sha1'], file.blob_id)

    def test_generic_agent_import_and_status_do_not_load_optional_sdks(self):
        script = '''
import importlib.abc
import sys
class RejectOfficialImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'programbench', 'huggingface_hub'}:
            raise AssertionError('Unexpected optional dependency import: ' + fullname)
sys.meta_path.insert(0, RejectOfficialImports())
from verification.runtime import run_event
result = run_event({}, {'comment': {'body': '@evaluate-agent /status'}}, (None, None, None, 'evaluate-agent'))
assert '在线' in result['summary']
'''
        subprocess.run([sys.executable, '-c', script], check=True, capture_output=True)
