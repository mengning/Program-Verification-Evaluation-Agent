import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verification import resources


class ResourceTests(unittest.TestCase):
    def test_official_request_prepares_resources_and_reuses_local_image(self):
        with TemporaryDirectory() as folder, \
                patch.object(resources, 'lookup'), \
                patch.object(resources, 'official_image', return_value=('image', [])) as image, \
                patch.object(resources, 'prepare_blobs') as blobs, \
                patch.object(resources, 'prepare_wheels') as wheels, \
                patch.object(resources, 'ensure_image') as helper, \
                patch.object(resources, 'docker') as docker:
            phases=[]
            resources.prepare_official('sample', folder, phases.append)
            self.assertEqual(phases, ['preparing_task_image', 'preparing_test_resources', 'preparing_evaluator_dependencies'])
            blobs.assert_called_once_with(folder, 'sample', cache_only=False)
            wheels.assert_called_once_with(folder, cache_only=False)
            image.assert_called_once()
            helper.assert_called_once()
            docker.assert_not_called()

    def test_missing_official_image_is_pulled_before_archive_preparation(self):
        with TemporaryDirectory() as folder, \
                patch.object(resources, 'lookup'), \
                patch.object(resources, 'official_image', side_effect=[ValueError('missing'), ('image', [])]), \
                patch.object(resources, 'official_ref', return_value='registry/task@sha256:abc'), \
                patch.object(resources, 'prepare_blobs'), \
                patch.object(resources, 'prepare_wheels'), \
                patch.object(resources, 'ensure_image'), \
                patch.object(resources, 'docker') as docker:
            resources.prepare_official('sample', folder)
            docker.assert_called_once_with('pull', '--platform', 'linux/amd64', 'registry/task@sha256:abc', timeout=1800)

    def test_cache_only_does_not_pull_missing_images(self):
        with patch.object(resources, 'image_info', side_effect=ValueError('missing')), \
                patch.object(resources, 'docker') as docker:
            with self.assertRaises(ValueError):
                resources.ensure_image('example', cache_only=True)
            docker.assert_not_called()

    def test_dependencies_are_verified_published_and_reused(self):
        payload=b'synthetic wheel'
        digest=hashlib.sha256(payload).hexdigest()
        with TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'requirements-eval.lock.txt').write_text('package==1 --hash=sha256:'+digest+'\n')
            def download(lock, target):
                target.mkdir()
                (target/'package.whl').write_bytes(payload)
            with patch.object(resources, 'ROOT', root), patch.object(resources, 'download_dependencies', side_effect=download) as run:
                cache=resources.prepare_wheels(root/'data')
                self.assertEqual((cache/'package.whl').read_bytes(),payload)
                self.assertEqual(resources.prepare_wheels(root/'data', cache_only=True),cache)
                self.assertEqual(run.call_count,1)
                (cache/'package.whl').write_bytes(b'corrupt')
                with self.assertRaises(ValueError):
                    resources.prepare_wheels(root/'data', cache_only=True)
                self.assertEqual(resources.prepare_wheels(root/'data'),cache)
                self.assertEqual(run.call_count,2)

    def test_invalid_download_does_not_publish_dependency_cache(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'requirements-eval.lock.txt').write_text('package==1 --hash=sha256:'+'0'*64+'\n')
            def download(lock, target):
                target.mkdir()
                (target/'package.whl').write_bytes(b'wrong')
            with patch.object(resources, 'ROOT', root), patch.object(resources, 'download_dependencies', side_effect=download):
                with self.assertRaisesRegex(ValueError,'checksum'):
                    resources.prepare_wheels(root/'data')
                self.assertFalse(any((root/'data/wheels').glob('*/package.whl')))

    def test_native_builder_is_created_from_repository_dockerfile(self):
        with patch.dict(resources.os.environ, {}, clear=True), \
                patch.object(resources, 'image_info', side_effect=[ValueError('missing'), {'Id':'image-id'}]), \
                patch.object(resources, 'docker') as docker:
            self.assertEqual(resources.native_image({'kind':'make-c'}),'image-id')
            self.assertEqual(docker.call_args.args[0],'build')
            self.assertIn('native',docker.call_args.args)
            self.assertEqual(docker.call_args.args[-1],resources.ROOT)

    def test_source_release_is_selected_by_locked_hash(self):
        payload = b'official source archive'
        checksum = hashlib.sha256(payload).hexdigest()
        release = {'urls': [{'filename': 'example-1.tar.gz', 'url': 'https://files.pythonhosted.org/example-1.tar.gz',
                            'digests': {'sha256': checksum}}]}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock = root / 'lock.txt'
            lock.write_text('example==1 --hash=sha256:' + checksum + '\n')
            with patch.object(resources.urllib.request, 'urlopen', side_effect=[
                    io.BytesIO(json.dumps(release).encode()), io.BytesIO(payload)]):
                resources.download_dependencies(lock, root / 'download')
            self.assertEqual((root / 'download/example-1.tar.gz').read_bytes(), payload)

    def test_unpublished_hash_is_rejected_before_artifact_download(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock = root / 'lock.txt'
            lock.write_text('example==1 --hash=sha256:' + '0' * 64 + '\n')
            with patch.object(resources.urllib.request, 'urlopen', return_value=io.BytesIO(b'{"urls": []}')) as fetch:
                with self.assertRaisesRegex(ValueError, 'unavailable'):
                    resources.download_dependencies(lock, root / 'download')
                self.assertEqual(fetch.call_count, 1)
