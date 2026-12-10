"""Public HTTP(S) and DNS for a single isolated benchmark job."""
from contextlib import closing
from functools import lru_cache
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from select import select
import socket
from socketserver import BaseRequestHandler, ThreadingUDPServer
import struct
import threading
from time import monotonic
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener


def is_public(address):
    return address.is_global and not (address.is_multicast or address.is_reserved)


def doh_request(endpoints, request, decode):
    for endpoint in endpoints:
        try:
            with opener.open(request(endpoint), timeout=3) as response:
                return decode(response)
        except (OSError, ValueError) as error:
            last_error = error
    raise OSError('Public DNS-over-HTTPS is unavailable') from last_error


def read_dns_json(response):
    data = json.load(response)
    if data.get('Status') not in (0, 3):
        raise ValueError('DNS resolver did not answer the query')
    return data


@lru_cache(maxsize=256)
def resolve_public(host, interval):
    try:
        address = ip_address(host)
    except ValueError:
        if '.' not in host or host.endswith(('.local', '.localhost', '.internal')):
            raise PermissionError('Public DNS name required') from None
        query = urlencode({'name': host, 'type': 'A'})
        data = doh_request(doh_json,
            lambda endpoint: Request(endpoint + '?' + query, headers={'Accept': 'application/dns-json'}),
            read_dns_json)
        records = [ip_address(row['data']) for row in data.get('Answer', []) if row['type'] == 1]
        if not records:
            raise LookupError('no such host')
        address = records[0]
    if not is_public(address):
        raise PermissionError('Public address required')
    return str(address)


def connect_public(target, port):
    address = resolve_public(target.rstrip('.').lower(), int(monotonic() // 300))
    if not upstream:
        return socket.create_connection((address, port), timeout=12)
    connection = HTTPConnection(upstream.hostname, upstream.port, timeout=12)
    try:
        connection.set_tunnel(address, port)
        connection.connect()
        return connection.sock
    except OSError:
        connection.close()
        raise


class Proxy(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    rbufsize = 0  # Leave the first TLS bytes and request bodies in the socket.
    timeout = 60

    def log_message(self, *args):
        pass

    def transfer(self, target, port, request=None):
        if not target or port not in (80, 443):
            self.send_error(403, 'Public HTTP(S) port required')
            return
        try:
            remote = connect_public(target, port)
        except PermissionError:
            self.send_error(403, 'Public Internet destination required')
            return
        except LookupError:
            self.send_error(502, 'no such host')
            return
        except (ValueError, OSError):
            self.send_error(502, 'Public destination unavailable')
            return

        self.close_connection = True
        with closing(remote):
            try:
                if request is None:
                    self.send_response_only(200, 'Connection Established')
                    self.end_headers()
                else:
                    remote.sendall(request)
                peers = {self.connection: remote, remote: self.connection}
                reading = set(peers)
                while reading:
                    ready, _, _ = select(reading, [], [], 60)
                    if not ready:
                        break
                    for peer in ready:
                        chunk = peer.recv(65536)
                        if chunk:
                            peers[peer].sendall(chunk)
                        elif peer is remote:
                            return
                        else:
                            reading.remove(peer)
                            remote.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def do_CONNECT(self):
        try:
            target = urlsplit('//' + self.path)
            if target.username or target.path or target.query or target.fragment:
                raise ValueError('Invalid CONNECT authority')
            port = target.port
        except ValueError:
            self.send_error(400)
            return
        self.transfer(target.hostname, port)

    def forward(self):
        try:
            url = urlsplit(self.path)
            if url.scheme != 'http' or url.username or url.fragment:
                raise ValueError('Expected a public absolute HTTP URL')
            port = url.port or 80
        except ValueError:
            self.send_error(400)
            return
        path = url.path or '/'
        if url.query:
            path += '?' + url.query
        excluded = {'host', 'connection', 'proxy-connection', 'proxy-authorization', 'keep-alive', 'upgrade'}
        excluded.update(token.strip().lower() for token in self.headers.get('Connection', '').split(','))
        headers = [f'{self.command} {path} HTTP/1.1', f'Host: {url.netloc}', 'Connection: close']
        headers.extend(f'{key}: {value}' for key, value in self.headers.items() if key.lower() not in excluded)
        self.transfer(url.hostname, port, ('\r\n'.join(headers) + '\r\n\r\n').encode('latin-1'))

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = forward


class DNSHandler(BaseRequestHandler):
    def handle(self):
        packet, connection = self.request
        if len(packet) < 12 or packet[2] & 0x80:
            return
        def read_wire(response):
            answer = response.read(65536)
            if (len(answer) < 12 or answer[:2] != packet[:2] or not answer[2] & 0x80
                    or (answer[3] & 0x0f) not in (0, 3)):
                raise ValueError('Invalid DNS response')
            return answer

        try:
            answer = doh_request(doh, lambda endpoint: Request(endpoint, data=packet, method='POST', headers={
                'Content-Type': 'application/dns-message', 'Accept': 'application/dns-message'}), read_wire)
        except OSError:
            flags = struct.unpack('!H', packet[2:4])[0]
            answer = packet[:2] + struct.pack('!H', 0x8082 | (flags & 0x0100)) + packet[4:6] + b'\0' * 6 + packet[12:]
        connection.sendto(answer, self.client_address)


def https_endpoints(name, *defaults):
    if not (configured := os.getenv(name)):
        return defaults
    url = urlsplit(configured)
    if url.scheme != 'https' or not url.hostname or url.username or url.query or url.fragment:
        raise ValueError(f'{name} must be a public HTTPS endpoint.')
    return (url.geturl(),)


if __name__ == '__main__':
    bind = os.environ['PB_EGRESS_BIND']
    proxy = os.getenv('PB_UPSTREAM_PROXY')
    upstream = urlsplit(proxy) if proxy else None
    if upstream and (upstream.scheme != 'http' or not upstream.hostname or not upstream.port or upstream.username):
        raise SystemExit('Expected an unauthenticated HTTP upstream proxy address.')
    opener = build_opener(ProxyHandler({'https': proxy} if proxy else {}))
    cloudflare = 'https://cloudflare-dns.com/dns-query'
    doh = https_endpoints('PB_DOH_ENDPOINT', 'https://dns.google/dns-query', cloudflare)
    doh_json = https_endpoints('PB_DOH_JSON_ENDPOINT', 'https://dns.google/resolve', cloudflare)
    with ThreadingUDPServer((bind, 53), DNSHandler) as dns, ThreadingHTTPServer((bind, 3128), Proxy) as web:
        dns.daemon_threads = True
        threading.Thread(target=dns.serve_forever, daemon=True).start()
        print('ProgramBench HTTP(S) and DNS egress ready', flush=True)
        web.serve_forever()
