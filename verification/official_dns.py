"""Reproduce a resolver address used by a frozen official test fixture."""
from .network import sidecar_image


# The 1.2.5 pingu golden stderr embeds the resolver that answered NXDOMAIN.
PINGU_RESOLVER = '10.0.0.2'
PINGU_DNS_BRANCH = 'd7a5dbbf1b14'

_ASSIGN_LOOPBACK = '''
import fcntl
import socket
import struct
import sys

def request(ip):
    return struct.pack('16sH2x4s16x', b'lo:pb-dns', socket.AF_INET, socket.inet_aton(ip))

with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    fcntl.ioctl(sock, 0x8916, request(sys.argv[1]))  # SIOCSIFADDR
    fcntl.ioctl(sock, 0x891c, request('255.255.255.255'))  # SIOCSIFNETMASK
'''

_FORWARD_DNS = '''
import socket
from socketserver import BaseRequestHandler, ThreadingUDPServer
import sys

class Relay(BaseRequestHandler):
    def handle(self):
        packet, listener = self.request
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as upstream:
            upstream.settimeout(8)
            upstream.connect((sys.argv[2], 53))
            try:
                upstream.send(packet)
                answer = upstream.recv(65535)
            except OSError:
                return
        listener.sendto(answer, self.client_address)

with ThreadingUDPServer((sys.argv[1], 53), Relay) as server:
    server.daemon_threads = True
    server.serve_forever()
'''


def attach_pingu_resolver(docker, container, gateway):
    # Assign the address inside this test container's network namespace. Docker
    # bridge allocations and the runner's real interfaces remain independent.
    docker('run', '--rm', '--pull', 'never', '--network', f'container:{container}',
           '--cap-drop', 'ALL', '--cap-add', 'NET_ADMIN', '--security-opt', 'no-new-privileges', '--read-only',
           '--entrypoint', 'python3', sidecar_image(docker), '-c', _ASSIGN_LOOPBACK, PINGU_RESOLVER)
    docker('exec', '-d', '--user', '65534:65534', container, 'python3', '-c', _FORWARD_DNS,
           PINGU_RESOLVER, gateway)
