import hashlib
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from verification import docker_io, resources


class ResourceTests(unittest.TestCase):
    def test_bundled_digest_applies_without_a_provisioned_data_directory(self):
        task = 'sheepla__pingu.926d475'
        name = 'programbench/sheepla_1776_pingu.926d475'
        with TemporaryDirectory() as folder, patch.object(docker_io, 'lookup', return_value=[{'image': name}]):
            pin = docker_io.official_ref(task, folder)
            self.assertRegex(pin, r'@sha256:[0-9a-f]{64}$')
            self.assertEqual(pin, docker_io.official_ref(task, folder, candidate_image=pin))
            with self.assertRaisesRegex(ValueError, '镜像配置不一致'):
                docker_io.official_ref(task, folder, candidate_image=name + '@sha256:' + '0' * 64)

    def test_official_fixture_requires_internal_network_and_attached_dns(self):
        fixture = {'network': 've-fixtures-example', 'dns': '172.20.0.2'}
        details = {'Internal': True, 'Driver': 'bridge', 'Labels': {'verification.fixture': 'example'},
                   'Containers': {'fixture': {'IPv4Address': '172.20.0.2/16'}}}
        with TemporaryDirectory() as folder:
            config = Path(folder) / 'official-network-fixtures.json'
            config.write_text(json.dumps({'example': fixture}))
            with patch.object(docker_io, 'docker', return_value=json.dumps([details]).encode()):
                self.assertEqual(fixture, docker_io.isolated_fixture(folder, 'example'))
                self.assertIsNone(docker_io.isolated_fixture(folder, 'other'))
            fixture['ca_volume'] = 've-fixtures-example-ca'
            config.write_text(json.dumps({'example': fixture}))
            ca = {'Driver': 'local', 'Labels': {'verification.fixture': 'example'}}
            responses = [json.dumps([details]).encode(), json.dumps([ca]).encode()]
            with patch.object(docker_io, 'docker', side_effect=responses):
                self.assertEqual(fixture, docker_io.isolated_fixture(folder, 'example'))
            ca['Labels']['verification.fixture'] = 'other'
            responses[1] = json.dumps([ca]).encode()
            with patch.object(docker_io, 'docker', side_effect=responses):
                with self.assertRaisesRegex(ValueError, 'same internal network'):
                    docker_io.isolated_fixture(folder, 'example')
            fixture.pop('ca_volume')
            fixture['resolver_volume'] = 've-fixtures-example-resolver'
            fixture['pytest_workers'] = 1
            config.write_text(json.dumps({'example': fixture}))
            resolver = {**ca, 'Labels': {'verification.fixture': 'example'}, 'Mountpoint': '/fixture-volume'}
            responses[1] = json.dumps([resolver]).encode()
            with patch.object(docker_io, 'docker', side_effect=responses):
                self.assertEqual({**fixture, 'resolver_file': '/fixture-volume/resolv.conf'},
                                 docker_io.isolated_fixture(folder, 'example'))
            details['Internal'] = False
            with patch.object(docker_io, 'docker', return_value=json.dumps([details]).encode()):
                with self.assertRaisesRegex(ValueError, 'internal Docker network'):
                    docker_io.isolated_fixture(folder, 'example')

    def test_wheel_cleanup_timeout_preserves_completed_evaluation(self):
        wheel = b'checked wheel'
        with TemporaryDirectory() as folder:
            root = Path(folder)
            wheels = root / 'wheels'
            wheels.mkdir()
            (wheels / 'sample.whl').write_bytes(wheel)
            (root / 'requirements-eval.lock.txt').write_text(f'sample==1 --hash=sha256:{hashlib.sha256(wheel).hexdigest()}\n')
            with (patch.object(docker_io, 'ROOT', root),
                  patch.object(docker_io, 'docker', return_value=b'mounted-helper'),
                  patch.object(docker_io.subprocess, 'run', side_effect=[subprocess.TimeoutExpired('docker rm', 30), None]) as clean):
                with self.assertWarnsRegex(RuntimeWarning, 'cleanup could not finish'):
                    with docker_io.wheel_volume(root) as volume:
                        self.assertTrue(volume.startswith('ve-wheels-'))
                self.assertEqual(clean.call_args.args[0], ['docker', 'volume', 'rm', volume])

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
