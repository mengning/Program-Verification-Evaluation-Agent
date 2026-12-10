"""Scoped DevStar repository calls. The credential never goes to subprocess jobs."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from .catalog import digest
from .source import MAX_COMPRESSED, normalize, safe_path
from .suites import NoRedirect

SHA = re.compile('[0-9a-f]{40}')
REPO = re.compile('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')


class Repository:
    def __init__(self, platform, repository, token):
        if not REPO.fullmatch(repository) or any(p in {'.', '..'} for p in repository.split('/')):
            raise ValueError('Invalid repository context.')
        self.platform = platform.rstrip('/')
        self.name = repository
        self.base = self.platform + '/api/v1/repos/' + repository
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, path, *, limit=2 * 1024 * 1024, optional=False, payload=None, upload=None):
        if not path.startswith('/') and path != '':
            raise ValueError('Invalid repository API path.')
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        content_type = 'application/json'
        if upload is not None:
            data, content_type = upload
        request = urllib.request.Request(self.base + path, data=data,
            headers={'Authorization': 'token ' + self.token, 'Content-Type': content_type})
        try:
            with self.opener.open(request, timeout=75) as response:
                value = response.read(limit + 1)
        except urllib.error.HTTPError as error:
            if optional and error.code == 404:
                return None
            if error.code >= 500:
                raise OSError(f'DevStar repository API returned {error.code}.') from None
            raise ValueError(f'DevStar repository API returned {error.code}.') from None
        if len(value) > limit:
            raise ValueError('Repository file exceeds the allowed size.')
        return value

    def api(self, path, *, optional=False, limit=2 * 1024 * 1024, payload=None):
        result = self.request(path, optional=optional, limit=limit, payload=payload)
        return None if result is None else json.loads(result)

    def reply(self, issue, event_id, username, summary):
        if not username:
            raise ValueError('DevStar 未提供评测 Bot 身份。')
        path = f'/issues/{issue}/comments'
        marker = f'<!-- evaluate-agent:event:{event_id} -->'
        page = 1
        while True:
            rows = self.api(f'{path}?limit=50&page={page}')
            for row in rows:
                author = (row.get('user') or {}).get('login', '')
                if author.casefold() == username.casefold() and marker in (row.get('body') or '').splitlines():
                    return int(row['id'])
            if len(rows) < 50:
                break
            page += 1
        row = self.api(path, payload={'body': f'{summary}\n\n{marker}'})
        return int(row['id'])

    def attach_report(self, comment_id, archive):
        path = f'/issues/comments/{int(comment_id)}/assets'
        if any(row['name'] == archive.name for row in self.api(path)):
            return
        boundary = uuid4().hex
        prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; filename="failure-analysis.zip"\r\n'
                  'Content-Type: application/zip\r\n\r\n').encode()
        data = prefix + archive.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
        self.request(path, upload=(data, f'multipart/form-data; boundary={boundary}'))

    def file(self, path, ref, *, limit=2 * 1024 * 1024, optional=False):
        if not SHA.fullmatch(ref):
            raise ValueError('Use a complete lowercase commit SHA.')
        encoded = urllib.parse.quote(safe_path(path).as_posix(), safe='/')
        return self.request('/raw/' + encoded + '?ref=' + ref,
                            limit=limit, optional=optional)

    def default_head(self):
        branch = urllib.parse.quote(self.api('')['default_branch'], safe='')
        ref = self.api('/branches/' + branch)['commit']['id']
        if not SHA.fullmatch(ref):
            raise ValueError('DevStar did not resolve the default branch to a fixed commit.')
        return ref

    def is_directory(self, path, ref):
        if not SHA.fullmatch(ref):
            raise ValueError('Use a complete lowercase commit SHA.')
        encoded = urllib.parse.quote(safe_path(path).as_posix(), safe='/')
        return isinstance(self.api('/contents/' + encoded + '?ref=' + ref, optional=True), list)

    def source_archive(self, ref):
        if not SHA.fullmatch(ref):
            raise ValueError('Use a complete lowercase commit SHA.')
        commit = self.api('/git/commits/' + ref)
        if commit.get('sha') != ref:
            raise ValueError('DevStar did not resolve the exact source commit.')
        return self.request('/archive/' + ref + '.tar.gz', limit=MAX_COMPRESSED)

    def prepare_source(self, ref, destination, *, source_dir=None):
        meta = normalize(self.source_archive(ref), destination, repository_archive=True,
                         require_build_script=False, source_dir=source_dir)
        meta['source_sha256'] = digest(destination)
        return {'repository': self.name, 'commit': ref, **meta, 'source_kind': 'repository', 'source_dir': source_dir}
