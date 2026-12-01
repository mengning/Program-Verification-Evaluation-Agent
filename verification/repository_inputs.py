"""Read CLI examples and assets as data and convert simple tests to replayable inputs."""
import base64
from collections import defaultdict
import gzip
import io
from itertools import islice, zip_longest
from pathlib import PurePosixPath
import re
import shlex
import tarfile
import zipfile

from .source import safe_path

ASSET_LIMIT = 32768
STDIN_LIMIT = 8192
VARIABLE = re.compile(r'\${(\w+)}|\$(\w+)')
TEST_FILE = re.compile(r'(^|/)(?:tests?/[^/]+\.sh|[^/]*(?:test|check)[^/]*\.sh|Makefile)$', re.I)
SIZE_ASSERTION = re.compile(r'\s*\|\s*wc\s+-c\s*\|\s*test\s+`cat`\s+-eq\s+\d+\s*$')
GZIP_PRODUCER = re.compile(r'^\(printf\s+(.+?)\s*\|\s*gzip\s*;\s*printf\s+(.+?)\)\s*\|\s*(.+)$')
FILE_SAMPLES = {
    'txt': (b'alpha\nbeta\nalpha\n', b' one\ttwo\r\nCaf\xc3\xa9\n\n'),
    'json': (b'{"alpha":[1,2],"beta":null}\n', b'[{"name":"alpha"},{"name":"beta"}]\n'),
    'csv': (b'name,value\nalpha,1\nbeta,2\n', b'name,value\n"alpha,beta",-1\n"",0\n'),
    'tsv': (b'name\tvalue\nalpha\t1\nbeta\t2\n', b'key\tvalue\nx\t\ny\t-1\n'),
    'bin': (bytes(range(32)), b'\x00\xff\x80\x00' * 8),
    'fa': (b'>alpha example\nACGTACGT\n>beta\nNNGTTA\n', b'>alpha\nacgt\nANNCTA\n>beta\nAAC\n'),
    'fq': (b'@alpha\nACGTACGT\n+\n!5I5I5!!\n@beta\nAANT\n+\nIIII\n',
           b'@alpha description\nACGT\nANNT\n+\nII5I\n!!II\n@beta\nAC\n+\nII\n'),
    'bed': (b'alpha\t1\t4\nbeta\t0\t2\n', b'alpha\t0\t2\nalpha\t4\t7\n'),
    'lst': (b'alpha\n', b'beta\nmissing\n'),
}
FORMAT_ALIASES = {'text': 'txt', 'fasta': 'fa', 'fna': 'fa', 'fastq': 'fq', 'list': 'lst'}
OUTPUT_LITERAL = re.compile(r"^\s*(print|puts|printf|writeln|console\.(?:log|error)|io\.write)"
                            r"\(\s*(?:\"[^\"\\\r\n]{1,60}\"|'[^'\\\r\n]{1,60}'|-?\d{1,6})\s*\)\s*;?\s*$")


def encoded(raw):
    try:
        text = raw.decode('utf-8')
        if '\x00' not in text:
            return text
    except UnicodeDecodeError:
        pass
    return {'base64': base64.b64encode(raw).decode()}


def recorded_file(source, name, *, limit=ASSET_LIMIT):
    name = safe_path(name).as_posix()
    member = source.getmember(name)
    if not member.isfile() or member.size > limit:
        raise ValueError('Fixture exceeds its size limit.')
    with source.extractfile(member) as stream:
        return stream.read()


def expand(text, constants):
    for _ in range(6):
        result = VARIABLE.sub(lambda m: constants.get(m[1] or m[2], m[0]), text)
        if result == text:
            return result
        text = result
        if len(text) > 8192:
            raise ValueError('Expanded test command exceeds its limit.')
    raise ValueError('Test command uses recursive variables.')


def simple_printf(text):
    """Decode literal shell printf formats without executing a shell."""
    if '%' in text.replace('%%', ''):
        raise ValueError('Dynamic printf format.')
    parts = re.split(r'(\\[0-7]{1,3}|\\[abfnrtv\\]|%%)', text)
    controls = {'a': 7, 'b': 8, 'f': 12, 'n': 10, 'r': 13, 't': 9, 'v': 11, '\\': 92}
    output = bytearray()
    for index, part in enumerate(parts):
        if index % 2 == 0:
            if '\\' in part:
                raise ValueError('Unsupported printf escape.')
            output.extend(part.encode())
        elif part == '%%':
            output.append(37)
        else:
            value = controls[part[1]] if part[1] in controls else int(part[1:], 8)
            output.append(value)
    return bytes(output)


def argument_asset(source, token, files):
    """Materialize a directly referenced asset, including an extensionless lookup."""
    if token.startswith('-'):
        _, equals, value = token.partition('=')
        if not equals:
            return
        token = value
    if token in ('.', './') or ('/' not in token and '.' not in token):
        return
    path = safe_path(token).as_posix()
    names = source.getnames()
    matching = ([path] if path in names else [name for name in names if
                 PurePosixPath(name).with_suffix('').as_posix() == path and PurePosixPath(name).suffix])
    for name in matching[:4]:
        files[name] = encoded(recorded_file(source, name))


def simple_invocation(source, command, target, *, documented=False):
    command = SIZE_ASSERTION.sub('', command)
    stdin = b''
    if gzip_input := GZIP_PRODUCER.fullmatch(command):
        front, tail = [shlex.split(part) for part in gzip_input.groups()[:2]]
        if len(front) != 1 or len(tail) != 1:
            raise ValueError('Unsupported gzip producer.')
        stdin = gzip.compress(simple_printf(front[0]), mtime=0) + simple_printf(tail[0])
        command = gzip_input[3]
    if re.search(r'[$`]', command) or len(command) > 4096:
        raise ValueError('Test needs shell evaluation.')
    lexer = shlex.shlex(command, posix=True, punctuation_chars='|&;<>()')
    lexer.whitespace_split = True
    words = list(lexer)
    # A literal stdout redirect in documentation is equivalent to capturing stdout.
    if documented and len(words) >= 2 and words[-2] == '>':
        safe_path(words[-1])
        words = words[:-2]
    if any(word in (';', '&&', '||', '&', '>', '>>', '(', ')') for word in words):
        raise ValueError('Test needs a shell or multiple commands.')
    if '|' in words:
        split = words.index('|')
        front, words = words[:split], words[split + 1:]
        if len(front) == 2 and front[0] == 'cat':
            stdin = recorded_file(source, front[1], limit=STDIN_LIMIT)
        elif len(front) == 2 and front[0] == 'printf':
            stdin = simple_printf(front[1])
        elif front and front[0] == 'echo' and front[1:] and not front[1].startswith('-'):
            stdin = (' '.join(front[1:]) + '\n').encode()
        else:
            raise ValueError('Unsupported source operation.')
    if len(words) >= 3 and words[-2] == '<' and not stdin:
        stdin = recorded_file(source, words[-1], limit=STDIN_LIMIT)
        words = words[:-2]
    if not words:
        raise ValueError('Expected a single call to the discovered CLI.')
    entry = words[0]
    allowed = entry == './' + target or (documented and
              (entry == target or entry.startswith('./') and safe_path(entry).name == target))
    if not allowed or any(w in ('|', '<', '>') for w in words[1:]):
        raise ValueError('Expected a single call to the discovered CLI.')
    files = {}
    for word in words[1:]:
        argument_asset(source, word, files)
    if len(stdin) > STDIN_LIMIT or len(files) > 4:
        raise ValueError('Harvested scenario exceeds input limits.')
    return {'argv': words[1:], 'stdin': encoded(stdin), 'files': files}


def sample_fixture(token, number):
    """Resolve an illustrative filename in a command into small format-valid bytes."""
    if token.startswith('-'):
        _, separator, token = token.partition('=')
        if not separator:
            return None
    if not re.fullmatch(r'(?:\./)?[\w.-]{1,80}(?:/[\w.-]{1,80}){0,2}', token):
        return None
    path = safe_path(token)
    compressed = path.suffix.lower() == '.gz'
    original = path.with_suffix('') if compressed else path
    suffix = original.suffix[1:].lower()
    corpus = FILE_SAMPLES.get(FORMAT_ALIASES.get(suffix, suffix))
    if not corpus:
        return None
    raw = corpus[number % len(corpus)]
    return path.as_posix(), encoded(gzip.compress(raw, mtime=0) if compressed else raw)


def documented_examples(archive, docs, target):
    if target is None:
        return []
    rows = []
    with tarfile.open(archive, 'r:gz') as source:
        for name, documentation in docs.items():
            for line_number, line in enumerate(documentation.splitlines(), 1):
                command = line.strip().removeprefix('$ ').strip('`').replace(r'\-', '-')
                if not re.match(r'(?:(?:\./)?[\w.-]+/)*' + re.escape(target) + r'(?:\s|$)|(?:cat|echo|printf)\s', command):
                    continue
                try:
                    invocation = simple_invocation(source, command, target, documented=True)
                    fixtures = {}
                    for word in invocation['argv']:
                        if proposal := sample_fixture(word, 0):
                            path, contents = proposal
                            if path not in invocation['files']:
                                fixtures[path] = contents
                    if len(invocation['files']) + len(fixtures) > 4:
                        continue
                except (ValueError, KeyError):
                    continue
                execution = {**invocation, 'files': {**invocation['files'], **fixtures}}
                rows.append({**execution, 'name': f'Documented example {name}:{line_number}'[:100],
                             'category': 'documented example',
                             '_provenance': {'kind': 'documentation', 'path': name, 'line': line_number}})
                if len(rows) >= 40:
                    return rows
    return rows


def script_examples(archive, docs, target, help_text, examples):
    """Use literal output expressions from the repository when the CLI accepts inline code."""
    options = []
    for line in help_text.splitlines():
        if re.search(r'\b(?:eval(?:uate)?|execute)\s+(?:an?\s+)?(?:code|script|string|statement|expression|expr)\b', line, re.I):
            if flag := re.match(r'^\s*(--[a-z][\w-]*|-[a-zA-Z])(?=[\s,=])', line):
                options.append(flag[1])
    if not options:
        return []
    suffixes = {PurePosixPath(name).suffix for row in examples for name in row['files']}
    suffixes.add('.' + target)
    with tarfile.open(archive, 'r:gz') as source:
        sample_paths = sorted(entry.name for entry in source if entry.isfile() and 0 < entry.size <= 64000
                              and PurePosixPath(entry.name).suffix in suffixes)[:40]
        scripts = {name: recorded_file(source, name, limit=64000).decode(errors='replace') for name in sample_paths}
    examples = {}
    for path, text in {**docs, **scripts}.items():
        for line, code in enumerate(text.splitlines(), 1):
            code = code.strip()
            match = OUTPUT_LITERAL.fullmatch(code)
            if match and match[1] not in examples:
                examples[match[1]] = (path, line, code)
    rows = []
    for name, (path, line, code) in sorted(examples.items()):
        for program in (code, f'{name}(0)', f'{name}("alpha")', f'{name}("Café")'):
            rows.append({'name': f'Inline output using {name}', 'category': 'inline code',
                         'argv': [options[0], program], 'stdin': '', 'files': {},
                         '_provenance': {'kind': 'generated', 'path': path, 'line': line, 'input_family': 'inline code'}})
    return rows[:24]


def upstream_examples(archive, target):
    if not target:
        return []
    cases = []
    with tarfile.open(archive, 'r:gz') as source:
        names = [name for name in source.getnames() if TEST_FILE.search(name)][:24]
        for name in names:
            member = source.getmember(name)
            if member.size > 96_000:
                continue
            with source.extractfile(member) as stream:
                script = stream.read().decode(errors='replace')
            script = re.sub(r'\\\n[ \t]*', ' ', script)
            constants = dict(re.findall(r'(?m)^([A-Za-z_]\w*)=["\']?([^"\'\n]*)["\']?$', script))
            for line_no, line in enumerate(script.splitlines(), 1):
                try:
                    line = line.strip().lstrip('@')
                    if not line or line.startswith('#'):
                        continue
                    raw = shlex.split(line, comments=True)
                    if len(raw) == 3 and re.fullmatch(r'[a-zA-Z_][\w-]*', raw[0]) and any(
                            char in raw[2] for char in (' ', '|', '$', '/')):
                        label, command = raw[1:]
                    else:
                        label, command = f'{name}:{line_no}', line
                    case = simple_invocation(source, expand(command, constants), target)
                except (ValueError, KeyError):
                    continue
                cases.append({**case, 'name': label[:100], 'category': 'upstream executable test',
                              '_provenance': {'kind': 'upstream_test', 'path': name, 'line': line_no}})
                if len(cases) == 48:
                    return cases
    return cases


def documented_extensions(text):
    return set(re.findall(r'(?<![\w.])\.([a-z0-9]{2,5})\b', text.lower()))


def operand_extensions(operand, description, docs):
    extensions = documented_extensions(re.sub(r'(?m)^\.[A-Z][A-Z]?\s+', '', description))
    if extensions:
        return extensions
    words = re.findall(r'[a-z]+', operand.lower())
    for word in words:
        if not word.endswith('file') or word == 'file':
            continue
        noun = word[:-4]
        inferred = []
        for content in docs.values():
            normalized = re.sub(r'(?m)^\.[A-Za-z]+\s+', '', content)
            normalized = ' '.join(normalized.lower().split())
            aliases = re.finditer(r'\b' + re.escape(noun) + r'\s+files?\b', normalized)
            for match in aliases:
                neighborhood = normalized[match.start():match.end() + 100]
                suffix = re.search(r'\b(?:suffix|extension)\b[^.]{0,40}\.([a-z0-9]{2,5})\b', neighborhood)
                if suffix:
                    inferred.append(suffix[1])
        if inferred:
            extensions.update(inferred)
    return extensions


def matched_assets(files, extensions):
    groups = defaultdict(list)
    for name in sorted(files):
        path = PurePosixPath(name)
        if path.suffix[1:].lower() in extensions and re.fullmatch(r'[A-Za-z0-9_.-]+', path.name):
            # Interleave suffixes and groups such as 646-* with the other families.
            groups[path.suffix, re.split(r'[-_]', path.stem)[0]].append(name)
    return [name for batch in zip_longest(*groups.values()) for name in batch if name is not None]


def encoding_input(name, documentation):
    normalized = ' '.join(documentation.lower().split())
    stem = PurePosixPath(name).stem.lower()
    profiles = (
        ('hz', r'\bhz\b', 'hz', 'ASCII 中文 ASCII\n'),
        ('jis', r'iso[ _-]*2022', 'iso2022_jp', 'ASCII 日本 ABC\n'),
        ('koi8', r'\bkoi8', 'koi8_r', 'ASCII Привет\n'),
    )
    for prefix, token, codec, text in profiles:
        if stem.startswith(prefix) and re.search(token, normalized):
            return encoded(text.encode(codec))
    return None


def file_option_examples(archive, sources, docs):
    rows = []
    texts = ('A\nABC [XYZ] {abc} ~\n', 'ASCII\nCafé Ω 東京\n', 'A B C\n\n\tD\n')
    documentation = '\n'.join(docs.values())
    with tarfile.open(archive, 'r:gz') as source:
        for flag, names in sources.items():
            group = []
            for index, name in enumerate(names):
                try:
                    staged = encoded(recorded_file(source, name))
                except (ValueError, KeyError):
                    continue
                payload = encoding_input(name, documentation)
                group.append({'name': f'{flag} with {PurePosixPath(name).name}', 'category': f'documented file {flag}',
                              'argv': [flag, './' + name], 'stdin': texts[index % len(texts)],
                              'files': {name: staged},
                              '_provenance': {'kind': 'repository_asset', 'path': name}})
                if payload is not None:
                    group.append({**group[-1], 'stdin': payload, 'name': f'{flag} encoded input with {PurePosixPath(name).name}'})
                if len(group) >= 16:
                    break
            rows.append(group)
    return list(islice((row for batch in zip_longest(*rows) for row in batch if row is not None), 64))


def character_map_examples(file_operands):
    """Exercise legacy encodings when the CLI accepts character-control files."""
    flag = next((flag for flag, paths in file_operands.items() if any(path.endswith('.flc') for path in paths)), None)
    if flag is None:
        return []
    samples = [
        ('ISO 2022 Japanese', 'g 0 94 B\n', ('Map 日本 label\n').encode('iso2022_jp')),
        ('ISO 2022 Korean', 'g 0 94 B\n', ('Map 한국 label\n').encode('iso2022_kr')),
        ('ISO 2022 designation and shifts', 'g 0 94 B\ng 1 96 A\ng 2 94 B\ng 3 94 B\n',
         b'Label \x0eA\x0fZ \x1bNA\x1bOZ \x1bnQ\x1boS \x1b~\xa1\x1b}\xa2\x1b|\xa3 \x1b(Bdone\n'),
        ('ISO 2022 alternating character sets', 'g 2 96 A\ng 3 96 A\ng L 0\ng R 1\n',
         b'\x1b)B\x1b*B\x1b+B\x1b-A\x1b.A\x1b/A Map \x8eX\x8fY\n'),
        ('HZ Chinese and tilde', 'h\n', ('Map 中文 ~~ end\n').encode('hz')),
        ('Shift-JIS Japanese', 'j\n', ('Map 日本 label\n').encode('shift_jis')),
        ('Double-byte example', 'b\n', ('One 日本 example\n').encode('shift_jis')),
        ('Freeze and continue mapping', r't a-f A' + '\nf\n' + r't \141 \x41' + '\nt c Z\n',
         b'abc fgh\n'),
        ('Mapped control characters', r't \a A' + '\n' + r't \e E' + '\n' + r't \t T' + '\n',
         b'start\a\tend\n'),
        ('Legacy escaped mapping characters', r't \b B' + '\n' + r't \f F' + '\n' + r't \n N' + '\n'
         + r't \r R' + '\n' + r't \v V' + '\n' + '0101 0x42\n', b'a\b\f\v\r\n'),
    ]
    rows = []
    for label, rule, text in samples:
        rows.append({'name': label, 'category': label, 'argv': [flag, './encoding.flc'],
                     'stdin': encoded(text), 'files': {'encoding.flc': 'flc2a\n' + rule},
                     '_provenance': {'kind': 'generated', 'input_family': 'documented character control'}})
    for rule in ('u\n', 't a-z A\n', 'g 0 94 B\n'):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as compressed:
            compressed.writestr(zipfile.ZipInfo('encoding.flc'), 'flc2a\n' + rule, compress_type=zipfile.ZIP_DEFLATED)
        rows.append({'name': 'Read a compressed character control file', 'category': 'Compressed character control',
                     'argv': [flag, './encoding.flc'], 'stdin': 'Café map\n',
                     'files': {'encoding.flc': encoded(stream.getvalue())},
                     '_provenance': {'kind': 'generated', 'input_family': 'compressed character control'}})
    return rows


def legacy_cli_examples(docs, archive, file_operands):
    rows = []
    retired = set()
    for content in docs.values():
        roff = content.replace(r'\-', '-')
        for match in re.finditer(r'(?m)^\.(?:B|BR|I)\s+"?(-[A-Za-z]|--[\w-]+)\b', roff):
            if re.search(r'\b(?:has been removed|was removed|is obsolete|no longer supported)\b',
                         ' '.join(roff[match.end():match.end() + 180].lower().split())):
                retired.add(match[1])
    rows.extend({'name': 'Report a removed CLI option', 'category': 'Removed option ' + flag,
                 'argv': [flag]} for flag in sorted(retired)[:8])
    with tarfile.open(archive, 'r:gz') as source:
        for flag, paths in file_operands.items():
            fonts = [path for path in paths if path.endswith('.flf')]
            for path in fonts[:8]:
                try:
                    data = recorded_file(source, path)
                except (KeyError, ValueError):
                    continue
                header, _, body = data.partition(b'\n')
                fields = header.split()
                if len(fields) < 7 or not fields[0].startswith(b'flf2a'):
                    continue
                for legacy in (b'-1', b'0', b'15'):
                    options = b' '.join([*fields[:4], legacy, fields[5]])
                    fixture = 'legacy.flf'
                    rows.append({'name': 'Read a font with legacy layout fields', 'category': 'Legacy font metadata',
                                 'argv': [flag, './' + fixture], 'stdin': 'abc and {xyz}\n',
                                 'files': {fixture: encoded(options + b'\n' + body)},
                                 '_provenance': {'kind': 'generated', 'input_family': 'legacy font metadata'}})
                break
    return rows


def shell_fixture_examples(archive, docs, options):
    """Use upstream parser input files as shell text, retaining observed output."""
    if not {'--transform', '--syntax'} <= options.keys() or not re.search(
            r'\bshell\s+(?:scripts?|syntax)\b|\bShellCheck\b', '\n'.join(docs.values()), re.I):
        return []
    rows = []
    with tarfile.open(archive, 'r:gz') as source:
        fixtures = [entry for entry in source if entry.isfile() and entry.size <= STDIN_LIMIT
                    and re.search(r'(?i)(?:^|/)(?:original|input|inputs|fixtures)/[\w.-]+\.(?:bash|sh)$', entry.name)]
        for index, entry in enumerate(fixtures[:24]):
            filename = PurePosixPath(entry.name).name
            data = encoded(source.extractfile(entry).read())
            flags = ('--transform', '--syntax', '--check', '--replace')
            for offset in (0, 1):
                mode = flags[(index + offset) % len(flags)]
                if mode not in options:
                    continue
                rows.append({'name': f'Process upstream shell text {filename}'[:100], 'category': 'Shell input ' + mode,
                             'argv': [mode, filename], 'files': {filename: data},
                             '_provenance': {'kind': 'repository_asset', 'path': entry.name,
                                             'input_family': 'upstream shell parser input'}})
    return rows
