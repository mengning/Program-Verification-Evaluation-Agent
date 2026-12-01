"""Client for the DevStar agent-events/v1 control plane."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .suites import NoRedirect

RUNTIME_PROTOCOL = 'agent-events/v1'
TASK_CONTRACT = 'agent-task/v1'


class DevStarEvents:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def platform_url(self):
        for name in ('VE_PLATFORM_URL', 'GITEA__URL', 'DEVSTAR_BASE_URL', 'DEVSTAR_PLATFORM_URL', 'SELF_URL'):
            if (url := os.getenv(name, '').strip().rstrip('/')):
                parsed = urllib.parse.urlsplit(url)
                if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
                        or parsed.query or parsed.fragment):
                    raise ValueError('DevStar 站点地址必须是可达的 HTTP(S) 根地址。')
                allowed = os.getenv('VE_ALLOWED_PLATFORM')
                if allowed and url != allowed.rstrip('/'):
                    raise ValueError('当前 DevStar 地址与控制器配置不一致。')
                return url
        raise ValueError('DevStar 未提供站点地址，请在 Runner 配置 VE_PLATFORM_URL。')

    def request(self, path, payload=None):
        token = (os.getenv('DEVSTAR_TOKEN') or os.getenv('GITHUB_TOKEN') or '').strip()
        if not token:
            raise ValueError('DevStar 未提供 Agent 实例凭据。')
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        request = urllib.request.Request(self.platform_url() + path, data=data,
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=65) as response:
                if response.status == 204:
                    return None
                raw = response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as error:
            if error.code >= 500:
                raise OSError(f'DevStar 事件接口返回 HTTP {error.code}。') from None
            raise ValueError(f'DevStar 事件接口返回 HTTP {error.code}。') from None
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError('DevStar 事件体过大。')
        return json.loads(raw) if raw else None

    def register(self, registration):
        self.request('/-/agent-services/instances/register', registration)

    def next_event(self):
        return self.request('/-/agent-services/instances/next-event')

    def heartbeat(self):
        self.request('/-/agent-services/instances/heartbeat', {})

    def progress(self, event_id, phase):
        self.request(f'/-/agent-services/events/{event_id}/progress', {'phase': phase})

    def ack(self, event_id, result):
        summary = result['message'] if 'message' in result else result['summary']
        self.request(f'/-/agent-services/events/{event_id}/ack', {'summary': summary, 'result': result})

    def fail(self, event_id, message):
        self.request(f'/-/agent-services/events/{event_id}/fail', {'error': message})
