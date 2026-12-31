"""Cross-language vectors and boundary probes from FossicDiscuz #106."""
import html
import json
import os
from pathlib import Path

import pytest

import release_data as release
from release_data import ReleaseDataError

FIXTURES = Path(__file__).parent / 'fixtures/release-data/v1'
CASES = sorted(FIXTURES.glob('*/*'))
MODES = ('strict', 'draft', 'migration')


def fixture(sortid):
    return next((FIXTURES / 'valid').glob(f'{sortid}-*.json')).read_bytes()


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def escape(raw):
    return html.escape(raw.decode('utf-8'), quote=False).replace('"', '&quot;').encode('utf-8')


def test_snapshot():
    assert len(CASES) == 45
    assert {p.stem for p in CASES if p.parent.name == 'valid'} == {
        '1-main', '2-hidden', '3-mixed', '9-environments',
    }
    assert {p.stem for p in CASES if p.parent.name == 'migration-or-draft'} == {
        '1-deleted', '1-empty-section', '1-missing-id', '1-unconfirmed', '9-deleted',
    }
    schema = Path(release.__file__).with_name('release-data.v1.schema.json')
    snapshot = json.loads(schema.read_bytes())
    assert snapshot['x-gameVersions'] == release.VERSIONS
    assert snapshot['x-knownBuilds'] == release.BUILDS
    assert snapshot['$defs']['environment']['properties']['gameVersion']['enum'] == list(release.VERSIONS)
    # Standalone CI/Docker needs only the exported files. Set FOSSIC_DISCUZ_ROOT
    # for a byte-for-byte comparison when syncing from a forum checkout.
    if 'FOSSIC_DISCUZ_ROOT' in os.environ:
        upstream = Path(os.environ['FOSSIC_DISCUZ_ROOT'])
        assert schema.read_bytes() == (upstream / 'docs/threadsort' / schema.name).read_bytes()
        source = upstream / 'tests/fixtures/release-data/v1'
        assert {p.relative_to(source): p.read_bytes() for p in source.rglob('*') if p.is_file()} == {
            p.relative_to(FIXTURES): p.read_bytes() for p in FIXTURES.rglob('*') if p.is_file()
        }


@pytest.mark.parametrize('path', CASES, ids=lambda p: p.name)
@pytest.mark.parametrize('mode', MODES)
def test_shared_vectors(path, mode):
    raw = path.read_bytes()
    sortid = int(path.name.split('-')[0])
    accepted = path.parent.name == 'valid' or (
        path.parent.name == 'migration-or-draft' and
        (mode == 'migration' or mode == 'draft' and not path.stem.endswith('-unconfirmed'))
    )
    if not accepted:
        for operation in (release.read, release.normalize):
            with pytest.raises(ReleaseDataError, match='^releaseData: '):
                operation(raw, sortid, mode)
        return
    normalized = release.normalize(raw, sortid, mode).encode('utf-8')
    stored = release.read(escape(normalized), sortid, mode)
    assert compact(stored) == normalized
    assert release.read(normalized, sortid, mode) == stored
    assert release.normalize(normalized, sortid, mode).encode('utf-8') == normalized


def test_exact_version_mapping():
    assert len(release.VERSIONS) == 21
    for key, value in release.VERSIONS.items():
        assert release.version_key(key) == release.version_key(value) == key
    assert release.version_key('0.98a-RC8') == 'modVersion_098x'
    assert release.version_key('0.985-RC10') == 'modVersion_0985x'
    for unknown in ('0.98?', '0.98a-RC9', ' 0.98', 0.98, None):
        assert release.version_key(unknown) is None
    assert len(release.LEGACY_DEPENDENCY_IDS) == 9
    assert not release.LEGACY_DEPENDENCY_IDS.intersection({'none', 'others'})


def test_only_absent_or_empty_uses_legacy():
    for missing in (None, '', b''):
        assert release.read(missing, 1) is None
    for raw in (' \n\t', 'null', '[]', '[', '{}', 'false', b'\xff', '\ud800', r'"\ud800"'):
        for mode in MODES:
            with pytest.raises(ReleaseDataError):
                release.read(raw, 1, mode)
    assert release.non_legacy_tids([(1, ''), (2, ''), (2, ''), (3, '[]'), (4, ' ')]) == {2, 3, 4}


def test_raw_first_exactly_one_layer():
    raw = fixture(1)
    assert release.read(escape(raw), 1) == release.read(raw, 1)
    assert release.read(raw, 1)['entries'][0]['name'] == '星图 "Ω" \\ &quot; 🌠'
    with pytest.raises(ReleaseDataError):
        release.read(escape(escape(raw)), 1)
    with pytest.raises(ReleaseDataError):
        release.normalize(escape(raw), 1)
    assert release.decode('{&quot;k&quot;:&quot;&#039;&#x27;&copy;&amp;gt;&quot;}', True) == {
        'k': "''&copy;&gt;",
    }


@pytest.mark.parametrize('raw', [r'{"a":[{"b":1,"\u0062":2}]}', '{"a":null,"a":1}',
                                 r'{"🌠":[],"\ud83c\udf20":{}}'])
def test_duplicate_keys(raw):
    with pytest.raises(ReleaseDataError, match='duplicate key'):
        release.decode(raw)


@pytest.mark.parametrize('token', [b'1.0', b'1e0', b'1e999', b'0', b'-1', b'4294967296', b'"1"',
                                   b'true', b'NaN', b'Infinity', b'-Infinity'])
def test_integer_tokens(token):
    raw = compact(json.loads(fixture(1))).replace(b'"revision":1', b'"revision":' + token)
    with pytest.raises(ReleaseDataError):
        release.normalize(raw, 1)


def test_parser_limits():
    def nested(n):
        return '[' * n + '0' + ']' * n

    assert isinstance(release.decode(nested(32)), list)
    for depth in (33, 5000):
        with pytest.raises(ReleaseDataError, match='depth'):
            release.decode(nested(depth))
    assert len(release.decode(json.dumps([0] * 9999))) == 9999
    with pytest.raises(ReleaseDataError, match='nodes'):
        release.decode(json.dumps([0] * 10000))
    release.check_stored_size('x' * 1572864)
    with pytest.raises(ReleaseDataError, match='storage'):
        release.read('x' * 1572865, 1)
    raw = fixture(1).ljust(262144)
    assert release.read(raw, 1) == release.read(escape(raw), 1) == release.read(fixture(1), 1)
    with pytest.raises(ReleaseDataError, match='input'):
        release.normalize(raw + b' ', 1)
    with pytest.raises(ReleaseDataError, match='decoded'):
        release.read(escape(raw + b' '), 1)


def maximum(sortid):
    """Port of release_maximum() in tests/release-data-fixture.php (no large blobs)."""
    data = json.loads(fixture(sortid))
    entry = data['entries'][0]
    data['entries'] = [entry]
    entry['files'][0]['hidden'] = True
    lists = [('authors', 64)]
    if sortid != 9:
        lists.extend([('translators', 64), ('dependencies', 128), ('conflicts', 128)])
    for field, n in lists:
        entry[field] = [{'text': str(i).ljust(128, '&'), 'note': '&' * 512} for i in range(n)]
    if sortid == 9:
        for i in range(1, 6):
            data['entries'].append(dict(entry, entryKey=f'extra{i}', files=[dict(entry['files'][0], aid=300+i)]))
    else:
        entry['description'] = '&' * 4096
    remaining = 262144 - len(compact(data))
    for i in range(199):
        file = {**entry['files'][0], 'aid': 1000 + i, 'displayName': ''}
        width = min(256, remaining - len(compact(file)) - 1)
        if width < 1:
            break
        file['displayName'] = '&' * width
        entry['files'].append(file)
        remaining -= len(compact(file)) + 1
    return compact(data) + b' ' * remaining


@pytest.mark.parametrize('sortid', [1, 2, 3, 9])
def test_maximum_round_trip(sortid):
    raw = maximum(sortid)
    assert len(raw) == 262144
    stored = release.for_storage(raw, sortid)
    assert 1024 * 1024 < len(stored.encode('utf-8')) <= 1572864
    assert release.read(stored, sortid) == json.loads(raw)
    with pytest.raises(ReleaseDataError, match='input'):
        release.normalize(raw + b' ', sortid)
    with pytest.raises(ReleaseDataError, match='decoded'):
        release.read(escape(raw + b' '), sortid)


def test_follow_flags_resolve_only_on_write_and_local_ref_id_is_preserved():
    data = json.loads(fixture(3))
    main, a, b = data['entries']
    a['aiDeclaration'] = b['aiDeclaration']
    a['dependencies'] = [{'refId': main['modId'], 'note': 'local'}]
    b['allowDirectDownload'] = False
    raw = compact(data)
    _, a, b = release.read(raw, 3)['entries']
    assert not b['allowDirectDownload'] and a['aiDeclaration']['status'] == 'no'
    assert a['dependencies'][0]['refId'] == 'Atlas'
    assert a['files'][0]['hidden'] is False
    main, a, b = release.read(release.for_storage(raw, 3), 3)['entries']
    assert a['dependencies'] == [{'refId': 'Atlas', 'note': 'local'}]
    assert a['aiDeclaration'] == main['aiDeclaration'] and not a['allowDirectDownload']
    assert b['allowDirectDownload'] and b['aiDeclaration']['status'] == 'no'
    assert all(file['hidden'] for file in main['files'])
    assert main['authors'][-1]['uid'] == 4000000000


def test_mod_ids_and_reference_graph():
    sortid, field = 3, 'modId'
    data = json.loads(fixture(sortid))
    main, addon = data['entries'][:2]
    main[field], addon[field] = 'FILTER', 'filter'
    addon['dependencies'] = [{'refId': 'FILTER', 'note': 'local'}, {'text': 'filter'}]
    addon['conflicts'] = [{'refId': 'FILTER'}, {'refId': 'External'}, {'refId': 'external'}]
    leaves = []
    saved = release.for_storage(compact(data), sortid, text_filter=lambda text: leaves.append(text) or text)
    assert 'FILTER' not in leaves and 'filter' in leaves and 'External' not in leaves
    assert release.read(saved, sortid)['entries'][1]['dependencies'] == addon['dependencies']
    main['dependencies'] = [{'refId': 'filter'}]
    with pytest.raises(ReleaseDataError, match='dependency cycle'):
        release.normalize(compact(data), sortid)
    main['dependencies'] = []
    for name in ('dependencies', 'conflicts'):
        for refs in ([{'entryKey': 'main'}], [{'modId': 'FILTER'}],
                     [{'refId': 'X', 'text': 'name'}], [{'note': 'alone'}], [{'refId': 'filter'}],
                     [{'refId': 'External'}, {'refId': 'External', 'note': 'again'}]):
            addon[name] = refs
            with pytest.raises(ReleaseDataError):
                release.normalize(compact(data), sortid, 'migration')
        addon[name] = []
    for bad in ('', '中文', 'a b', 'x/y', 'none', 'others', 'X' * 129, False, None, 'FILTER'):
        addon[field] = bad
        with pytest.raises(ReleaseDataError):
            release.read(compact(data), sortid, 'migration')
    addon[field] = 'X' * 128
    assert release.read(compact(data), sortid)['entries'][1][field] == addon[field]
    del addon[field]
    with pytest.raises(ReleaseDataError, match='missing'):
        release.read(compact(data), sortid)
    for mode in ('draft', 'migration'):
        assert field not in release.read(compact(data), sortid, mode)['entries'][1]


@pytest.mark.parametrize('reverse', [False, True])
def test_broken_owner_vetoes_download_and_count_in_either_order(reverse):
    data = json.loads((FIXTURES / 'invalid/1-shared-broken.json').read_bytes())
    if reverse:
        data['entries'].reverse()
    raw = compact(data)
    assert release.conflicting_aids(data['entries']) == {101}
    assert release.download_owner(raw, 1, 101) is None
    assert 101 not in release.download_owners(escape(raw), 1)
    with pytest.raises(ReleaseDataError):
        release.read(raw, 1, 'migration')


@pytest.mark.parametrize('files', [[{'aid': 102}], [{'aid': '102'}], {'aid': '102.0'},
                                   {'x': {'aid': ' 1.02e2 '}}, [None, {'aid': 102.0}]])
def test_projection_scans_bad_keys_and_malformed_files_before_isolation(files):
    data = json.loads(fixture(3))
    main, broken, other = data['entries']
    broken.update(entryKey='main', name=None, files=files)
    other['allowDirectDownload'] = False
    assert release.conflicting_aids([main]) == set()
    assert release.conflicting_aids(data['entries']) == {102}
    owners = release.download_owners(compact(data), 3)
    assert set(owners) == {103, 104}
    assert owners[103]['entryKey'] == 'main' and owners[103]['allowDirectDownload']
    assert not owners[104]['allowDirectDownload']  # No inheritance at read time.
    broken['files'] = [{'aid': 123}]
    assert set(release.download_owners(compact(data), 3)) == {102, 103, 104}


@pytest.mark.parametrize('reverse', [False, True])
def test_broken_sibling_cannot_release_an_addon_aid(reverse):
    data = json.loads(fixture(3))
    main, good, broken = data['entries']
    good['allowDirectDownload'] = True
    broken['files'][0]['aid'] = good['files'][0]['aid']
    broken['name'] = None
    if reverse:
        data['entries'] = [main, broken, good]
    raw = compact(data)
    assert release.download_owner(raw, 3, 101) is None
    assert set(release.download_owners(raw, 3)) == {102, 103}
    broken['files'][0]['aid'] = 123
    raw = compact(data).replace(b'"name":null', b'"name":' + b'9' * 5000)
    assert release.download_owner(raw, 3, 101)['allowDirectDownload']
    assert set(release.download_owners(raw, 3)) == {101, 102, 103}


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('files', [[[{'aid': 104}]], {'wrapper': [{'aid': '104'}]}])
def test_nested_file_owner_vetoes_download(files, reverse):
    data = json.loads(fixture(3))
    main, broken, good = data['entries']
    assert good['allowDirectDownload'] and good['files'][0]['aid'] == 104
    if reverse:
        data['entries'] = [main, good, broken]
    broken['files'] = files
    raw = compact(data)
    assert release.conflicting_aids(data['entries']) == {104}
    assert release.download_owner(raw, 3, 104) is None
    assert set(release.download_owners(raw, 3)) == {102, 103}


def test_file_scan_budgets_are_shared_across_entries_and_count_scalars():
    entries = [{'files': [None] * (release.MAX_NODES - 2)}, {'files': []}]
    assert release.conflicting_aids(entries) == set()
    entries[1]['files'].append(None)
    with pytest.raises(ReleaseDataError, match='nodes'):
        release.conflicting_aids(entries)

    files = [None]
    for _ in range(release.MAX_DEPTH - 1):
        files = [files]
    assert release.conflicting_aids([{'files': files}]) == set()
    with pytest.raises(ReleaseDataError, match='depth'):
        release.conflicting_aids([{'files': [files]}])


def test_download_projection_keeps_global_errors_fatal():
    for stem in ('3-cycle', '3-duplicate-id', '3-duplicate-key'):
        raw = (FIXTURES / 'invalid' / f'{stem}.json').read_bytes()
        with pytest.raises(ReleaseDataError):
            release.download_owners(raw, int(stem[0]))
    data = json.loads(fixture(1))
    data['entries'].append({'files': [{'aid': 101}]})
    data['revision'] = 0
    assert release.download_owner(compact(data), 1, 101) is None
    with pytest.raises(ReleaseDataError):
        release.download_owner(compact(data), 1, 999)


def test_game_conflicts_do_not_hide_independent_patches():
    data = json.loads(fixture(9))
    data['entries'].append({'files': [{'aid': 201}]})
    assert set(release.download_owners(compact(data), 9)) == {202, 203}


def test_only_editable_leaves_are_filtered_and_revalidated():
    leaves = []

    def clean(text):
        leaves.append(text)
        return text.replace('外部作者', '匿名')

    stored = release.for_storage(fixture(3), 3, text_filter=clean)
    assert release.read(stored, 3)['entries'][0]['authors'][1]['text'] == '匿名'
    assert 'main' not in leaves and '站外' in leaves and 'https://example.org/atlas' in leaves
    with pytest.raises(ReleaseDataError, match='invalid format'):
        release.normalize(fixture(1), 1, text_filter=lambda text: '' if text == '主包' else text)
    with pytest.raises(ReleaseDataError, match='input'):
        release.normalize(maximum(1), 1, text_filter=lambda text: '长文件名' if text == '主包' else text)


@pytest.mark.parametrize('field, count', [('authors', 65), ('translators', 65), ('dependencies', 129),
                                         ('conflicts', 129), ('files', 201), ('entries', 33)])
def test_array_limits(field, count):
    data = json.loads(fixture(1))
    owner = data if field == 'entries' else data['entries'][0]
    owner[field] = [None] * count
    with pytest.raises(ReleaseDataError, match='array limit'):
        release.normalize(compact(data), 1)


@pytest.mark.parametrize('change, error', [
    ({'sourceUrl': 'https://invalid_host/page'}, 'invalid HTTP URL'),
    ({'sourceUrl': 'ftp://example.org'}, 'invalid HTTP URL'),
    ({'sourceUrl': 'https://u%xx@example.org'}, 'invalid HTTP URL'),
    ({'sourceUrl': 'https://example.org:000080'}, 'invalid HTTP URL'),
    ({'updateDate': '2026-02-29'}, 'invalid date'),
    ({'name': ' leading'}, 'whitespace'),
    ({'name': 'bad\0text'}, 'invalid text'),
    ({'unknown': 1}, 'unknown property'),
    ({'dependencies': [{'text': 'Atlas', 'refId': 'Atlas'}]}, 'invalid reference'),
])
def test_entry_fields(change, error):
    data = json.loads(fixture(1))
    data['entries'][0].update(change)
    with pytest.raises(ReleaseDataError, match=error):
        release.read(compact(data), 1, 'migration')


def test_migration_preserves_unselected_versions_but_new_writes_reject():
    data = json.loads(fixture(1))
    data['entries'][0]['gameVersions'] = ['modVersion_098x']
    for mode in ('strict', 'draft'):
        with pytest.raises(ReleaseDataError, match='unselected game version'):
            release.read(compact(data), 1, mode)
    assert len(release.read(compact(data), 1, 'migration')['entries'][0]['files'][0]['gameVersions']) == 2


def test_context_hidden_and_cycle():
    with pytest.raises(ReleaseDataError, match='primary source'):
        release.normalize(fixture(1), 2)
    for sortid, mode in [(True, 'strict'), (4, 'migration'), (1, 'public')]:
        with pytest.raises(ReleaseDataError, match='invalid context'):
            release.read(fixture(1), sortid, mode)
    data = json.loads(fixture(3))
    main, a, b = data['entries']
    main['dependencies'] = [{'refId': b['modId']}]
    b['dependencies'] = [{'refId': a['modId']}]
    with pytest.raises(ReleaseDataError, match='dependency cycle'):
        release.normalize(compact(data), 3)
    main['files'][0]['hidden'] = 'true'
    with pytest.raises(ReleaseDataError, match='expected boolean'):
        release.read(compact(data), 3)


@pytest.mark.parametrize('sortid', [1, 9])
def test_optional_update_date(sortid):
    data = json.loads(fixture(sortid))
    entry = data['entries'][0]
    for date in ('', '2024-02-29'):
        entry['updateDate'] = date
        assert release.read(release.normalize(compact(data), sortid), sortid)['entries'][0]['updateDate'] == date
    for date in (None, 0, ' ', '2024-2-29', '20240229', '2025-02-29', '2026-W12-1'):
        entry['updateDate'] = date
        with pytest.raises(ReleaseDataError):
            release.read(compact(data), sortid, 'migration')


@pytest.mark.parametrize('sortid', [1, 2, 3])
def test_mod_source_requirements(sortid):
    data = json.loads(fixture(sortid))
    entry = data['entries'][0]
    if sortid != 3:
        del entry['translators']
    if sortid == 1:
        entry['sourceUrl'] = 'https://example.org/'
        assert 'sourceUrl' not in release.read(compact(data), sortid)['entries'][0]
    assert release.normalize(compact(data), sortid)
    for field in {1: [], 2: ['nameEn', 'sourceUrl'], 3: ['nameEn', 'sourceUrl', 'translators']}[sortid]:
        value = entry.pop(field)
        with pytest.raises(ReleaseDataError):
            release.normalize(compact(data), sortid)
        entry[field] = value


@pytest.mark.parametrize('platform', ['android', 'other', 'unknown'])
def test_game_migration_normalizes_legacy_platforms_only(platform):
    data = json.loads(fixture(9))
    targets = data['entries'][0]['files'][0]['compatibilities']
    targets[0]['platform'] = platform
    targets[1]['platform'] = 'universal'
    with pytest.raises(ReleaseDataError, match='invalid choice'):
        release.read(compact(data), 9)
    entry = release.read(compact(data), 9, 'migration')['entries'][0]
    assert entry['files'][0]['compatibilities'] == [targets[1], targets[2]]


def test_game_author_and_direct_download_defaults():
    data = json.loads(fixture(9))
    main, patch = data['entries']
    del main['authors']
    main['allowDirectDownload'] = True
    patch['followMainDirectDownload'] = True
    assert not release.read(compact(data), 9)['entries'][1]['allowDirectDownload']
    saved = release.read(release.for_storage(compact(data), 9), 9)
    assert saved['entries'][0]['authors'] == [] and saved['entries'][1]['allowDirectDownload']
    del main['name']
    with pytest.raises(ReleaseDataError, match='name missing'):
        release.normalize(compact(data), 9)


def test_normalized_byte_limit():
    # The unescaped form fits exactly, but inserting the required default does not.
    data = json.loads(maximum(1))
    main = data['entries'][0]
    del main['files'][0]['hidden']
    main['name'] += 'x' * (262144 - len(compact(data)))
    raw = compact(data)
    assert len(raw) == 262144 and release.read(raw, 1)['entries'][0]['files'][0]['hidden'] is False
    with pytest.raises(ReleaseDataError, match='input'):
        release.normalize(raw, 1)



def test_normalized_node_limit():
    # Four root nodes, 33 per entry (including the four lists), two per text
    # reference: 4 + 13*33 + 2*(12*384 + 175) = 9999 before hidden defaults.
    data = json.loads(fixture(1))
    data['entries'] = []
    for i in range(13):
        entry = json.loads(fixture(1))['entries'][0]
        entry.update(entryKey=f'addon{i}' if i else 'main', modId=f'mod{i}')
        entry['files'][0]['aid'] += i
        entry['authors'] = entry['translators'] = [{'text': 'x'}] * 64
        entry['dependencies'] = [{'text': 'x'}] * (128 if i < 12 else 47)
        entry['conflicts'] = [{'text': 'x'}] * (128 if i < 12 else 0)
        data['entries'].append(entry)
    raw = compact(data)
    assert release.read(raw, 1) is not None
    with pytest.raises(ReleaseDataError, match='nodes'):
        release.normalize(raw, 1)
