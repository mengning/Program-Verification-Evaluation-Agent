"""Run an isolated job network using only the execution node's Docker daemon."""
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import ip_network
import json
import os
from pathlib import Path
import re
import socket
import subprocess
from urllib.parse import urlsplit
import uuid


@dataclass(frozen=True)
class Egress:
    network: str
    gateway: str
    resolver: str
    pytest_workers: int = 2
    go_cache_tasks: tuple[str, ...] = ()

    def resolver_mount(self):
        return ['--mount', f'type=bind,src={self.resolver},dst=/etc/resolv.conf,readonly']

    def args(self, *, bypass=(), mount_resolver=True):
        proxy = f'http://{self.gateway}:3128'
        # Reserved .invalid hosts must surface NXDOMAIN through the job's DNS.
        no_proxy = ','.join(('localhost', '127.0.0.1', '::1', '.invalid', *bypass))
        resolver = self.resolver_mount() if mount_resolver else []
        return ['--network', self.network,
                *resolver,
                '-e', f'http_proxy={proxy}', '-e', f'https_proxy={proxy}',
                '-e', f'HTTP_PROXY={proxy}', '-e', f'HTTPS_PROXY={proxy}',
                '-e', f'no_proxy={no_proxy}', '-e', f'NO_PROXY={no_proxy}',
                '-e', 'all_proxy=', '-e', 'ALL_PROXY=']


def configured_egress(docker):
    path = os.getenv('VE_EGRESS_PROFILE')
    if not path:
        return None
    profile = Path(path)
    value = json.loads(profile.read_text())
    name, service, volume = (value[key] for key in ('network', 'gateway_container', 'volume'))
    workers = value.get('pytest_workers', 2)
    go_tasks = value.get('go_cache_tasks', [])
    if type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError('Invalid egress pytest worker count.')
    if not isinstance(go_tasks, list) or any(not isinstance(task, str) or not re.fullmatch(r'[\w.-]+', task)
                                            for task in go_tasks):
        raise ValueError('Invalid Go cache task IDs in the egress profile.')
    if not all(re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}', item) for item in (name, service, volume)):
        raise ValueError('Invalid local egress profile.')
    [network] = json.loads(docker('network', 'inspect', name))
    gateway = next((row['IPv4Address'].partition('/')[0] for row in (network.get('Containers') or {}).values()
                    if row['Name'] == service), None)
    if (not network.get('Internal') or network.get('Driver') != 'bridge' or not gateway
            or (network.get('Labels') or {}).get('programbench.egress') != volume):
        raise ValueError('The egress profile requires an internal bridge and its configured gateway.')
    [storage] = json.loads(docker('volume', 'inspect', volume))
    mount = storage.get('Mountpoint', '')
    if (storage['Driver'] != 'local' or not Path(mount).is_absolute() or any(c in mount for c in ',\r\n')
            or (storage.get('Labels') or {}).get('programbench.egress') != name
            or not profile.with_name('resolv.conf').is_file()):
        raise ValueError('Invalid egress resolver volume.')
    return Egress(name, gateway, str(Path(mount) / 'resolv.conf'), workers, tuple(go_tasks))


def online_enabled():
    mode = os.getenv('VE_NETWORK_MODE', 'online')
    if mode not in {'online', 'offline'}:
        raise ValueError('VE_NETWORK_MODE must be online or offline.')
    return mode == 'online'


def sidecar_image(docker):
    try:
        return docker('container', 'inspect', '--format', '{{.Image}}', socket.gethostname()).decode().strip()
    except (ValueError, subprocess.CalledProcessError):
        # Standalone CLI calls can run directly on the Docker host.
        return 'python:3.12-slim'


def cleanup(docker, *args):
    try:
        docker(*args, timeout=30)
    except (ValueError, OSError, subprocess.SubprocessError):
        pass


@contextmanager
def job_egress(docker, *, constraints=None, go_cache_tasks=()):
    if not online_enabled():
        yield None
        return
    if existing := configured_egress(docker):
        yield existing
        return

    proxy = os.getenv('VE_UPSTREAM_PROXY') or os.getenv('https_proxy') or os.getenv('HTTPS_PROXY') or ''
    if proxy:
        parsed = urlsplit(proxy)
        if parsed.scheme != 'http' or not parsed.hostname or not parsed.port or parsed.username:
            raise ValueError('The runner upstream proxy must be an unauthenticated HTTP URL.')
    image = sidecar_image(docker)
    network = 've-egress-' + uuid.uuid4().hex[:14]
    gateway = network + '-gateway'
    uplink = network + '-uplink'
    volume = network + '-config'
    try:
        docker('network', 'create', '--internal', '--opt', 'com.docker.network.bridge.gateway_mode_ipv4=isolated', network)
        docker('network', 'create', uplink)
        [isolated] = json.loads(docker('network', 'inspect', network))
        subnet = ip_network(isolated['IPAM']['Config'][0]['Subnet'])
        address = str(subnet.network_address + 2)
        docker('volume', 'create', volume)
        files = {'resolv.conf': f'nameserver {address}\noptions timeout:5 attempts:2\n'}
        if constraints is not None:
            files['pip-constraints.txt'] = constraints
        write_files = ('import json,sys; from pathlib import Path; '
                       'files=json.load(sys.stdin); '
                       '[Path("/config", name).write_text(data) for name,data in files.items()]')
        docker('run', '--rm', '-i', '--network', 'none',
               '--mount', f'type=volume,src={volume},dst=/config',
               '--entrypoint', 'python3', image, '-c', write_files, input=json.dumps(files).encode())
        [storage] = json.loads(docker('volume', 'inspect', volume))
        resolver = str(Path(storage['Mountpoint']) / 'resolv.conf')
        env = ['-e', f'PB_EGRESS_BIND={address}', '-e', f'PB_UPSTREAM_PROXY={proxy}']
        for name in ('PB_DOH_ENDPOINT', 'PB_DOH_JSON_ENDPOINT'):
            if value := os.getenv(name):
                env.extend(['-e', f'{name}={value}'])
        server = Path(__file__).with_name('job_gateway.py').read_text()
        docker('run', '--rm', '-d', '--name', gateway, '--network', uplink,
               '--network', f'name={network},ip={address}', '--read-only', '--user', '65534:65534',
               '--cap-drop', 'ALL', '--cap-add', 'NET_BIND_SERVICE', '--security-opt', 'no-new-privileges',
               '--memory', '192m', '--pids-limit', '96', *env, '--entrypoint', 'python3', image, '-u', '-c', server)
        probe = ('import socket,sys,time;\nfor _ in range(20):\n'
                 ' try:\n  with socket.create_connection((sys.argv[1],3128),0.5): break\n'
                 ' except OSError: time.sleep(0.25)\nelse: raise SystemExit("Egress gateway did not start")')
        docker('exec', gateway, 'python3', '-c', probe, address, timeout=15)
        yield Egress(network, address, resolver, go_cache_tasks=tuple(go_cache_tasks))
    finally:
        cleanup(docker, 'rm', '-f', gateway)
        cleanup(docker, 'network', 'rm', network)
        cleanup(docker, 'network', 'rm', uplink)
        cleanup(docker, 'volume', 'rm', volume)
