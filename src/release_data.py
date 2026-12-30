"""Discuz releaseData v1: validate persisted grants on read, resolve follows only on write.

The bundled schema is the unmodified Discuz export. As in FossicReleaseData,
use its fixed shape vocabulary and implement the conditionals/domain rules below.
"""
from __future__ import annotations

import html
import json
import math
import re
from collections.abc import Callable, Iterable
from datetime import date
from graphlib import CycleError, TopologicalSorter
from ipaddress import IPv6Address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

RAW_BYTES = 256 * 1024
STORED_BYTES = 1536 * 1024
MAX_DEPTH = 32
MAX_NODES = 10_000
_SCHEMA = json.loads(Path(__file__).with_name('release-data.v1.schema.json').read_text(encoding='utf-8'))
VERSIONS: dict[str, str] = _SCHEMA['x-gameVersions']
BUILDS: dict[str, str] = _SCHEMA['x-knownBuilds']
_EXTERNAL_KEYS = {value: key for key, value in VERSIONS.items()}
LEGACY_DEPENDENCY_IDS = frozenset({
    'lw_lazylib', 'shaderLib', 'MagicLib', 'lunalib', 'nexerelin', 'BoxUtil',
    'MixinLib', 'ctb_animation', 'self_UIUtil',
})
_SOURCES = {1: 'original', 2: 'repost', 3: 'translation', 9: None}
_Object = dict[str, Any]
_Filter = Callable[[str], str]


def version_key(value: object) -> str | None:
    """Exact option ID, sort-9 public value or verified build. Never guess by prefix."""
    if not isinstance(value, str):
        return None
    if value in VERSIONS:
        return value
    return BUILDS.get(value) or _EXTERNAL_KEYS.get(value)


def non_legacy_tids(rows: Iterable[tuple[int, str]]) -> set[int]:
    """Block legacy mappings and grants for nonempty or ambiguous releaseData EAVs."""
    seen: set[int] = set()
    blocked: set[int] = set()
    for tid, value in rows:
        if tid in seen or value != '':
            blocked.add(tid)
        seen.add(tid)
    return blocked


class ReleaseDataError(ValueError):
    """Invalid releaseData is never a signal to use old mappings or permissions."""

    def __init__(self, reason: str):
        self.conflicts: set[int] = set()
        super().__init__(f'releaseData: {reason}')


def _check(ok: bool, reason: str) -> None:
    if not ok:
        raise ReleaseDataError(reason)


def _size(value: str | bytes, limit: int, reason: str) -> None:
    _check(isinstance(value, (str, bytes)) and len(value) <= limit, reason)
    if isinstance(value, str):
        try:
            _check(len(value.encode('utf-8')) <= limit, reason)
        except UnicodeEncodeError:
            raise ReleaseDataError('Malformed UTF-8 characters') from None


def check_stored_size(value: str | bytes) -> None:
    _size(value, STORED_BYTES, 'storage > 1536 KiB')


# htmlspecialchars_decode(ENT_QUOTES, HTML401) decodes just five characters,
# including numeric spellings. Do not expand other author-supplied entities.
_ENTITY = re.compile(r'&(?:amp|quot|lt|gt|#0*(?:34|38|39|60|62)|#[xX]0*(?:22|26|27|3[cCeE]));')
_SURROGATE = re.compile(r'[\ud800-\udfff]')


def _unique_object(pairs: list[tuple[str, Any]]) -> _Object:
    result: _Object = {}
    for key, value in pairs:
        _check(not key.startswith('\0'), 'The decoded property name is invalid')
        _check(not _SURROGATE.search(key), 'Unpaired UTF-16 surrogate')
        _check(key not in result, 'duplicate key')
        result[key] = value
    return result


def _parse_integer(token: str) -> int | float:
    # PHP decodes oversized integer tokens as floats. Don't let Python's digit
    # limit turn an invalid number in one entry into a document-wide failure.
    return int(token) if len(token.lstrip('-')) <= 19 else float(token)


def _reject_constant(_: str) -> None:
    raise ReleaseDataError('Syntax error')


def _check_tree(value: Any, depth: int = 0, nodes: int = 0, *, legacy=False) -> int:
    # Count values (including root and containers), but not member names.
    nodes += 1
    _check(nodes <= MAX_NODES, 'nodes > 10000')
    if isinstance(value, (list, dict)):
        _check(depth < MAX_DEPTH, 'Maximum stack depth exceeded')
        for child in value.values() if isinstance(value, dict) else value:
            nodes = _check_tree(child, depth + 1, nodes, legacy=legacy)
    elif isinstance(value, str) and not legacy:
        _check(not _SURROGATE.search(value), 'Unpaired UTF-16 surrogate')
    return nodes


def _parse_float(token: str) -> float:
    value = float(token)
    _check(math.isfinite(value), 'invalid number')
    return value


def decode(raw: str | bytes, stored: bool = False, *, legacy=False) -> Any:
    """Parse untrusted UTF-8 JSON without collapsing duplicate object members."""
    if stored:
        check_stored_size(raw)
    else:
        _size(raw, RAW_BYTES, 'input > 256 KiB')
    try:
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        if stored:
            if '"' not in raw and '&quot;' in raw:
                raw = _ENTITY.sub(lambda m: html.unescape(m[0]), raw)
            _size(raw, RAW_BYTES, 'decoded > 256 KiB')
        data = json.loads(raw, object_pairs_hook=_unique_object, parse_int=_parse_integer,
                          parse_float=_parse_float, parse_constant=_reject_constant)
    except ReleaseDataError:
        raise
    except UnicodeDecodeError:
        raise ReleaseDataError('Malformed UTF-8 characters') from None
    except RecursionError:
        raise ReleaseDataError('Maximum stack depth exceeded') from None
    except ValueError:
        raise ReleaseDataError('Syntax error') from None
    # Legacy arrays isolate unpaired surrogates when serializing each individual row.
    _check_tree(data, legacy=legacy)
    return data


def _http_url(value: str) -> bool:
    if not re.fullmatch(r'https?://[!-~]+', value, re.I | re.ASCII):
        return False
    try:
        url = urlsplit(value)
        userinfo, _, authority = url.netloc.rpartition('@')
        if not url.hostname or not re.fullmatch(r"(?:[\w.!~*'();:&=+$,-]|%[0-9][0-9A-Fa-f])*", userinfo):
            return False
        # PHP parse_url accepts an empty port or a numeric prefix in up to five
        # characters. Only look past the closing bracket of an IPv6 literal.
        port = authority.rsplit(']', 1)[-1].partition(':')[2]
        if port:
            number = re.match(r'[+-]?[0-9]+', port)
            if len(port) > 5 or not number or not 0 <= int(number[0]) <= 65535:
                return False
        if ':' in url.hostname:
            IPv6Address(url.hostname)
            return '%' not in url.hostname
        host = url.hostname.removesuffix('.')
        return len(host) <= 253 and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                                        for part in host.split('.'))
    except ValueError:
        return False


def _text(value: str, rule: _Object, path: str, mode: str) -> None:
    _check(isinstance(value, str) and not re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', value),
           f'{path} invalid text')
    if 'maxLength' in rule:
        _check(len(value) <= rule['maxLength'] and value.strip(' \t\n\r') == value,
               f'{path} invalid length or whitespace')
    if 'pattern' in rule:
        _check(re.search(rule['pattern'], value) is not None, f'{path} invalid format')
    if 'enum' in rule:
        historical = mode == 'migration' and path.endswith('.status') and value == 'undeclared'
        _check(value in rule['enum'] or historical, f'{path} invalid choice')
    if 'not' in rule:
        _check(value not in rule['not']['enum'], f'{path} reserved')
    if rule.get('format') == 'uri':
        _check(_http_url(value), f'{path} invalid HTTP URL')
    elif rule.get('format') == 'date':
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ReleaseDataError(f'{path} invalid date') from None
        _check(parsed.isoformat() == value, f'{path} invalid date')


# #107 stores incomplete historical facts, never placeholders for missing metadata.
_MIGRATION_OPTIONAL = {'dependencies', 'authors', 'translators', 'gameVersions', 'name',
                       'description', 'modType', 'language', 'safeRemoval', 'resourceType',
                       'stability', 'installation'}


def _shape(value: Any, rule: _Object, mode: str, path: str, text_filter: _Filter | None) -> Any:
    if '$ref' in rule:
        rule = _SCHEMA['$defs'][rule['$ref'].removeprefix('#/$defs/')]
    if 'oneOf' in rule:
        # Closed, disjoint reference shapes. Filter only the selected branch.
        for alternative in rule['oneOf']:
            try:
                _shape(value, alternative, mode, path, None)
            except ReleaseDataError:
                continue
            return value if text_filter is None else _shape(value, alternative, mode, path, text_filter)
        raise ReleaseDataError(f'{path} invalid reference')
    kind = rule['type']
    if kind == 'object':
        _check(isinstance(value, dict), f'{path} expected object')
        for key in rule['required']:
            if mode != 'strict' and key in ('modId', 'resourceId'):
                continue
            if (mode == 'migration' and re.fullmatch(r'\$\.entries\[\d+\]', path)
                    and (key in _MIGRATION_OPTIONAL or (key == 'source' and 'resourceId' in rule['properties']))):
                continue
            _check(key in value, f'{path}.{key} missing')
        for key, item in value.items():
            _check(key in rule['properties'], f'{path} unknown property')
            value[key] = _shape(item, rule['properties'][key], mode, f'{path}.{key}', text_filter)
    elif kind == 'array':
        _check(isinstance(value, list) and len(value) <= rule['maxItems'], f'{path} array limit')
        allow_empty = (mode == 'migration' and re.fullmatch(r'\$\.entries\[\d+\]\.(authors|gameVersions)', path))
        _check(len(value) >= rule['minItems'] or (mode != 'strict' and path.endswith('.files'))
               or bool(allow_empty), f'{path} empty')
        if 'items' not in rule:  # Envelope only; validate each entry separately.
            return value
        for i, item in enumerate(value):
            value[i] = _shape(item, rule['items'], mode, f'{path}[{i}]', text_filter)
        if rule.get('uniqueItems'):
            _check(len(set(value)) == len(value), f'{path} duplicate')
    elif kind == 'integer':
        _check(type(value) is int and rule.get('minimum', 1) <= value <= rule.get('maximum', 1),
               f'{path} invalid integer')
    elif kind == 'boolean':
        _check(type(value) is bool, f'{path} expected boolean')
    elif kind == 'string':
        _check(isinstance(value, str), f'{path} expected string')
        if text_filter is not None and rule.get('x-editable'):
            value = text_filter(value)
        _text(value, rule, path, mode)
    else:
        raise RuntimeError('Unsupported releaseData schema rule')
    return value


def _entry_rules(entry: _Object, i: int, sortid: int, mode: str) -> None:
    if mode == 'migration':
        entry.setdefault('authors', [])
        entry.setdefault('gameVersions', [])
    game = sortid == 9
    _check((i == 0) == (entry['entryKey'] == 'main'), 'invalid primary')
    if i == 0:
        _check(game or entry['source'] == _SOURCES[sortid], 'primary source')
        _check(not entry['followMainAi'] and not entry['followMainDirectDownload'], 'main cannot follow')
    ai = entry['aiDeclaration']
    used = any(ai[k] != 'none' for k in ('code', 'art', 'audio', 'text'))
    _check((ai['status'] == 'yes') == used, 'inconsistent AI declaration')
    _check(entry['updateMode'] != 'manual' or 'updateDate' in entry, 'manual date missing')
    if mode != 'migration' and entry['source'] != 'original':
        _check('sourceUrl' in entry and 'authorization' in entry and (game or 'nameEn' in entry),
               'source, authorization or English name missing')
    if entry.get('source') == 'translation':
        _check((mode == 'migration' and 'translators' not in entry) or bool(entry.get('translators')),
               'missing translator')
    if not game and 'modType' in entry and 'safeRemoval' in entry:
        _check((entry['modType'] != 'utility' or entry['safeRemoval']) and
               (entry['modType'] != 'misc' or not entry['safeRemoval']), 'unsafe category')


_Environment = tuple[str, str, str, str, str, str]


def _environments(file: _Object) -> set[_Environment]:
    targets: set[_Environment] = set()
    for env in file['compatibilities']:
        _check((env['platform'] == 'other') == ('platformNote' in env), 'invalid platform note')
        version, build = env['gameVersion'], env['build']
        _check(build not in BUILDS or BUILDS[build] == version, 'build mismatch')
        target = (version, build, env['platform'], env.get('platformNote', ''), env['arch'], env['jdk'])
        _check(target not in targets, 'duplicate environment')
        targets.add(target)
    return targets


_Targets = dict[int, set[_Environment]]


def _entry_files(entry: _Object, game: bool, mode: str) -> tuple[dict[int, _Object], _Targets]:
    files: dict[int, _Object] = {}
    targets: _Targets = {}
    covered: set[str] = set()
    for file in entry['files']:
        aid = file['aid']
        _check(aid not in files, 'duplicate aid')
        files[aid] = file
        file.setdefault('hidden', False)
        if game:
            targets[aid] = _environments(file)
            covered.update(target[0] for target in targets[aid])
        else:
            covered.update(file['gameVersions'])
    _check(mode == 'migration' or covered.issubset(entry['gameVersions']), 'unselected game version')
    _check(mode != 'strict' or covered.issuperset(entry['gameVersions']), 'empty partition')
    return files, targets


def _packages(entry: _Object, files: dict[int, _Object], targets: _Targets, mode: str) -> None:
    for file in entry['files']:
        aid = file['aid']
        package = file.get('requiresPackage')
        if mode == 'migration' and file['purpose'] == 'patch' and not package:
            continue
        _check((file['purpose'] in ('addon', 'patch')) == bool(package), 'package dependency')
        if not package or 'aid' not in package:
            continue
        base = package['aid']
        _check(base in files and base != aid and files[base]['purpose'] in ('full', 'tool', 'patch'),
               'invalid base package')
        _check(file['purpose'] != 'patch' or files[base]['purpose'] != 'patch', 'patch cycle')
        _check(targets[aid] <= targets[base], 'base environment mismatch')


def _references(entry: _Object, field: str, own_id: str | None) -> set[str]:
    seen: set[str] = set()
    for ref in entry.get(field, []):
        if 'refId' in ref:
            target = ref['refId']
            _check(target != own_id, 'self reference')
            _check(target not in seen, f'duplicate {field} refId')
            seen.add(target)
    return seen


def _validate(data: Any, sortid: int, mode: str, text_filter: _Filter | None = None,
              *, conflicts: set[int] | None = None, issues: list[str] | None = None) -> _Object:
    _check(type(sortid) is int and sortid in _SOURCES and mode in ('strict', 'draft', 'migration'),
           'invalid context')
    game = sortid == 9
    field = 'resourceId' if game else 'modId'
    properties = _SCHEMA['properties']
    entries_rule = properties['entries']['oneOf'][int(game)].copy()
    item_rule = entries_rule.pop('items')
    _shape(data, {**_SCHEMA, 'properties': {**properties, 'entries': entries_rule}}, mode, '$', text_filter)
    entries: dict[str, _Object] = {}
    graph: dict[str, set[str]] = {}
    files: dict[int, _Object] = {}
    targets: _Targets = {}
    packages: dict[str, tuple[dict[int, _Object], _Targets]] = {}
    for i, entry in enumerate(data['entries']):
        try:
            _shape(entry, item_rule, mode, f'$.entries[{i}]', text_filter)
            _entry_rules(entry, i, sortid, mode)
            local_files, local_targets = _entry_files(entry, game, mode)
            own_id = entry.get(field)
            edges = _references(entry, 'dependencies', own_id)
            _references(entry, 'conflicts', own_id)
        except ReleaseDataError as error:
            if conflicts is None:
                raise
            if issues is not None:
                issues.append(f'entries[{i}] {error}')
            continue
        key = entry['entryKey']
        _check(key not in entries, 'duplicate entryKey')
        entries[key] = entry
        if own_id is not None:
            _check(own_id not in graph, f'duplicate {field}')
            graph[own_id] = edges
        if game:
            packages[key] = local_files, local_targets
        for aid, file in local_files.items():
            if conflicts is not None and aid in conflicts:
                continue
            _check(aid not in files, 'duplicate aid')
            files[aid] = file
            if game:
                targets[aid] = local_targets[aid]

    # A shared base can satisfy its own entry, never another entry. Dropping
    # an invalid package can invalidate dependents already checked in this pass.
    while game:
        removed = False
        for key, entry in list(entries.items()):
            local_files, local_targets = packages[key]
            try:
                _packages(entry, files | local_files, targets | local_targets, mode)
            except ReleaseDataError as error:
                if conflicts is None:
                    raise
                if issues is not None:
                    issues.append(f'{key} {error}')
                for aid in local_files:
                    files.pop(aid, None)
                    targets.pop(aid, None)
                if field in entry:
                    del graph[entry[field]]
                del entries[key]
                removed = True
        if not removed:
            break
    try:
        TopologicalSorter(graph).prepare()
    except CycleError:
        raise ReleaseDataError('dependency cycle') from None
    data['entries'] = list(entries.values())
    return data


_NUMERIC = re.compile(r'\s*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*', re.ASCII)


def conflicting_aids(entries: list[Any]) -> set[int]:
    """Even malformed owners can veto access. Identity here is raw array position."""
    nodes = 0

    def file_aids(node: Any, depth: int) -> Iterable[int]:
        nonlocal nodes
        nodes += 1
        _check(nodes <= MAX_NODES, f'nodes > {MAX_NODES}')
        if not isinstance(node, (dict, list)):
            return
        _check(depth <= MAX_DEPTH, f'file depth > {MAX_DEPTH}')
        for key, value in node.items() if isinstance(node, dict) else enumerate(node):
            if key == 'requiresPackage':  # References never claim ownership.
                continue
            if key == 'aid':
                aid = float(value) if isinstance(value, str) and _NUMERIC.fullmatch(value) else value
                if type(aid) in (int, float) and 1 <= aid <= 4294967295 and int(aid) == aid:
                    yield int(aid)
            yield from file_aids(value, depth + 1)

    owners: dict[int, int] = {}
    conflicts: set[int] = set()
    for i, entry in enumerate(entries):
        files = entry.get('files') if isinstance(entry, dict) else None
        for aid in file_aids(files, 1):
            if owners.setdefault(aid, i) != i:
                conflicts.add(aid)
    return conflicts


def project_entries(stored: str | bytes, sortid: int, requested: int | None = None,
                    *, issues: list[str] | None = None):
    data = decode(stored, stored=True)
    _check(isinstance(data, dict) and isinstance(data.get('entries'), list), 'expected entries')
    conflicts = conflicting_aids(data['entries'])
    # Match PHP's unconditional veto before validating the envelope.
    if requested is not None and requested in conflicts:
        return [], conflicts, False
    size = len(data['entries'])
    try:
        _validate(data, sortid, 'migration', conflicts=conflicts, issues=issues)
    except ReleaseDataError as error:
        error.conflicts = conflicts
        raise
    return data['entries'], conflicts, len(data['entries']) == size


def _download_projection(stored: str | bytes, sortid: int, requested: int | None) -> dict[int, _Object]:
    entries, conflicts, _ = project_entries(stored, sortid, requested)
    return {file['aid']: entry for entry in entries for file in entry['files']
            if file['aid'] not in conflicts}


def download_owners(stored: str | bytes, sortid: int) -> dict[int, _Object]:
    """Only these aid keys are countable; check the owner's stored grant separately."""
    return _download_projection(stored, sortid, None)


def download_owner(stored: str | bytes, sortid: int, aid: int) -> _Object | None:
    """Look up a single attachment without falling back to legacy grants."""
    if type(aid) is not int:
        return None
    return _download_projection(stored, sortid, aid).get(aid)


def read(stored: str | bytes | None, sortid: int, mode: str = 'strict') -> _Object | None:
    """Return None only for a missing/empty value. Never inherit permissions at read time."""
    if stored is None or stored == '' or stored == b'':
        return None
    return _validate(decode(stored, stored=True), sortid, mode)


def normalize(raw: str | bytes, sortid: int, mode: str = 'strict',
              text_filter: _Filter | None = None) -> str:
    """Validate form JSON, optionally filter editable leaves, then resolve stored values."""
    data = _validate(decode(raw), sortid, mode)
    if text_filter is not None:
        _validate(data, sortid, mode, text_filter)
    main = data['entries'][0]
    for entry in data['entries']:
        if entry['followMainAi']:
            entry['aiDeclaration'] = main['aiDeclaration'].copy()
        if entry['followMainDirectDownload']:
            entry['allowDirectDownload'] = main['allowDirectDownload']
    # PHP JSON_UNESCAPED_UNICODE still escapes the Unicode line separators.
    normalized = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    normalized = normalized.replace('\u2028', r'\u2028').replace('\u2029', r'\u2029')
    # Filters, inherited values and hidden defaults can increase both budgets.
    _validate(decode(normalized), sortid, mode)
    return normalized


def for_storage(raw: str | bytes, sortid: int, mode: str = 'strict',
                text_filter: _Filter | None = None) -> str:
    """Apply Discuz ENT_COMPAT escaping once; moderation remains the caller's job."""
    normalized = normalize(raw, sortid, mode, text_filter)
    stored = html.escape(normalized, quote=False).replace('"', '&quot;')
    check_stored_size(stored)
    return stored
