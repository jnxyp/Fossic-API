"""HTTP contract vectors are generated from synthetic Discuz rows, not live forum data."""
import json
from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, text

import api
import cache
import main
from cache import SnapshotCache
from download_transfer import transfer
from mod_releases import legacy_dependencies
from release_data import LEGACY_DEPENDENCY_IDS
from tables import FORUM_POST, MEMBER, ForumAttachment, ForumThread, ForumTypeOption, ForumTypeOptionVar
from test_games import games
from test_mods_integration import session
from test_release_observations import attach, fixture, publish, split, NOW

SAMPLES = Path(__file__).parent / 'fixtures' / 'http-v2'


def projected(manager, kind='mods', full=False):
    return json.loads(manager.get_response(kind, 'v2_' + kind + ('_all' if full else '')))


def seed(db):
    db.execute(MEMBER.insert(), [{'uid': 2, 'username': '小星', 'status': 0},
                                 {'uid': 4000000000, 'username': '仅限内部', 'status': -1}])
    db.execute(text('INSERT INTO pre_forum_modrating_summary VALUES (1,12,4.5,2)'))
    db.get(ForumThread, 1).replies = 22
    data = split()
    a, b = data['entries']
    a.update(updateDate='2024-02-29')
    del a['translators']
    b.update(name='附属补丁', nameEn='Addon', dependencies=[{'refId': a['modId'], 'note': '必需'}])
    b['aiDeclaration'].update(status='yes', art='assisted')
    b['files'][0]['gameVersions'] = ['modVersion_098x']
    attach(db, 101, 0)
    attach(db, 102, 15)
    publish(db, data)
    hidden = fixture('2-hidden')
    for file in hidden['entries'][0]['files']:
        file['aid'] += 10
        attach(db, file['aid'], 7, tid=2)
    publish(db, hidden, tid=2)
    game = fixture('9-environments')
    base, patch = game['entries']
    base.update(name='游戏资源', allowDirectDownload=True)
    base['updateDate'] = ''
    base['files'][0]['hidden'] = True
    base['files'][1].update(version='1.3', format='self_extracting', compatibilities=[
        {'gameVersion': 'modVersion_098x', 'platform': 'linux'}])
    patch.pop('authors')
    patch['updateDate'] = '2024-02-29'
    for aid in (201, 202, 203):
        attach(db, aid, aid - 200, tid=20)
    publish(db, game, tid=20)


def test_http_vectors_single_read_single_observation(games, monkeypatch):
    seed(games)
    manager = SnapshotCache()
    monkeypatch.setattr(cache.time, 'time', lambda: NOW)
    monkeypatch.setattr(api, 'snapshot_cache', manager)
    monkeypatch.setattr(main, 'snapshot_cache', manager)
    monkeypatch.setattr(main, 'refresh_cache', lambda: manager.refresh(games))
    observed = []
    original = manager.stats_store.apply_observations

    def observe(db, batch, **kw):
        observed.append(kw['kind'])
        return original(db, batch, **kw)

    monkeypatch.setattr(manager.stats_store, 'apply_observations', observe)
    sql = []
    event.listen(games.bind, 'before_cursor_execute', lambda *args: sql.append(args[2]))
    with TestClient(main.app) as client:
        assert observed == ['mod', 'game']
        lookups = [q for q in sql if 'FROM pre_common_member' in q]
        assert len(lookups) == 2
        assert all('SELECT pre_common_member.uid, pre_common_member.username, pre_common_member.status' in q
                   for q in lookups)
        assert sum('JOIN pre_forum_typeoptionvar' in q for q in sql) == 2
        sql.clear()
        spec = client.get('/openapi.json').json()
        paths = spec['paths']
        schemas = spec['components']['schemas']
        assert set(schemas['Compatibility']['properties']) == {'gameVersion', 'platform'}
        assert schemas['Compatibility']['properties']['platform']['enum'] == ['windows', 'macos', 'linux', 'universal']
        assert schemas['GameFile']['properties']['purpose']['enum'] == ['full', 'patch']
        assert schemas['ReferenceCandidate']['properties']['kind']['const'] == 'mod'
        for dto in ('ModV2', 'GameV2', 'PublicFile', 'GameFile'):
            assert not {'authorization', 'notes', 'updateMode'} & schemas[dto]['properties'].keys()
        assert not {'source', 'sourceUrl', 'translators', 'dependencies', 'conflicts', 'aiDeclaration',
                    'installation', 'resourceType', 'resourceId', 'stability'} & schemas['GameV2']['properties'].keys()
        assert 'requiresPackage' not in schemas['GameFile']['properties']
        for name in ('mods', 'games', 'references'):
            path = '/v2/' + name
            assert path in paths
            body = client.get(path)
            assert body.status_code == 200 and body.headers['content-type'] == 'application/json'
            assert body.json() == json.loads((SAMPLES / (name + '.json')).read_text(encoding='utf-8'))
            assert '仅限内部' not in body.text
        assert [w['tid'] for w in client.get('/v2/mods').json()] == [2, 1, 1]
        for name in ('mods', 'games'):
            expected = json.loads((SAMPLES / (name + '-v1.json')).read_text(encoding='utf-8'))
            assert client.get('/' + name).json() == expected
        a, b = [w for w in projected(manager) if w['tid'] == 1]
        assert a['rating'] == b['mod_rating'] == {'score': 4.5, 'count': 12}
        assert a['replies'] == b['replies'] == 22
        assert a['aiDeclaration']['status'] == 'no' and b['aiDeclaration']['status'] == 'yes'
        assert not a['allowDirectDownload'] and a['files'][0]['downloadUrl'] is None
        assert a['files'][0]['downloadCount'] == 0
        assert b['allowDirectDownload'] and b['files'][0]['downloadUrl'].endswith('action=moddownload&aid=102')
        assert b['files'][0]['hidden'] and b['total_count'] == b['current_count'] == 15
        assert b['gameVersions'] == ['modVersion_098x'] and len(a['gameVersions']) == 2
        assert a['authors'][0] == dict(uid=2, username='小星', available=True, note='当前维护者')
        assert a['authors'][1] == dict(text='外部作者', note='原作者')
        assert not a['authors'][2]['available']
        refs = client.get('/v2/references').json()
        assert {r['tid'] for r in refs if r['id'] == 'Atlas'} == {1, 2}
        assert len(refs) == 3 and all(r['kind'] == 'mod' for r in refs)
        base, patch = client.get('/v2/games').json()
        assert base['authors'][0] == a['authors'][0] and patch['authors'] == []
        assert base['updateDate'] == NOW - 300 and patch['updateDate'] == a['updateDate']
        assert base['partitions'][0]['fileVersion'] == '多版本'
        assert base['total_count'] == patch['total_count'] == 3
        assert base['files'][1]['purpose'] == 'patch'
        assert len(base['files'][0]['compatibilities']) == 3
        assert base['files'][0]['downloadUrl'].endswith('action=gamedownload&aid=201')
        assert [f['attachment_id'] for f in client.get('/games').json()[0]['game_releases']] == [202]
        legacy = client.get('/mods').json()
        assert len(legacy) == 3
        assert all(isinstance(m['mod_name_en'], str) for m in legacy)
        assert next(m for m in legacy if m['thread_meta']['tid'] == 2)['mod_releases'] == []
        status = client.get('/status').json()['cache']['mods']
        assert (status['thread_count'], status['entry_count'], status['v1_only_count']) == (4, 3, 2)
        assert not sql


@pytest.mark.skipif(not shutil.which('node'), reason='Optional v1 UI guard needs Node')
def test_actual_every_is_mod(games):
    seed(games)
    games.delete(games.get(ForumTypeOptionVar, (3, 3, 78, 102)))
    games.commit()
    manager = SnapshotCache()
    assert manager.refresh(games)['mods']
    for name in ('mods', 'mods_all'):
        body = manager.get_response('mods', name)
        assert len(json.loads(body)) >= 3
        subprocess.run(['node', str(Path(__file__).with_name('legacy-is-mod.cjs'))], input=body, check=True)


def test_partial_empty_intersection_and_unknown_count(session):
    data = split()
    a, b = data['entries']
    a['files'][0]['gameVersions'] = ['modVersion_098x']
    a['files'].append(dict(a['files'][0], aid=1001, gameVersions=['modVersion_0985x']))
    attach(session, 101, None)
    publish(session, data)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    work, = projected(manager)
    assert work['files'][0]['downloadCount'] is None and work['current_count'] == 0
    assert work['gameVersions'] == ['modVersion_098x'] and len(work['files']) == 1
    session.delete(session.get(ForumAttachment, 101))
    session.get(ForumThread, 1).dateline = NOW - 30
    publish(session, data)
    assert manager.refresh(session)['mods']
    assert not projected(manager) and json.loads(manager.get_references()) == []
    legacy = next(m for m in json.loads(manager.get_response('mods','mods')) if m['thread_meta']['tid'] == 1)
    assert legacy['mod_releases'] == [] and legacy['mod_version'] == ''
    assert legacy['mod_update_date'] > 0 and len(legacy['mod_game_versions']) == 2


def test_bad_owner_and_invalid_main_do_not_remove_other_public_work(session, caplog):
    data = split()
    a, b = data['entries']
    a['name'] = 123
    a['files'][0]['aid'] = '102'
    b['files'].append(dict(b['files'][0], aid=103))
    attach(session, 102, 20)
    attach(session, 103, 10)
    publish(session, data)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    assert 'entries[0].name expected string' in caplog.text
    addon, = projected(manager)
    assert not addon['isPrimary'] and addon['total_count'] == 10
    assert [f['aid'] for f in addon['files']] == [103]
    assert addon['rating'] == {'score': None, 'count': 0}
    assert manager.get_status()['mods']['isolated_count'] == 1
    assert all(m['thread_meta']['tid'] != 1 for m in json.loads(manager.get_response('mods','mods')))


@pytest.mark.parametrize('target', ['MODS_V2', 'REFERENCES'])
def test_encoder_rolls_back_ledger_and_every_projection(session, monkeypatch, target):
    publish(session, fixture('1-main'))
    attach(session, 101, 6)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    old, refs = manager.get_snapshot('mods'), manager.get_references()
    session.get(ForumAttachment, 101).downloads = 50
    data = fixture('1-main')
    data['entries'][0]['name'] = '改名'
    publish(session, data)

    def fail(*args, **kwargs):
        raise ValueError('synthetic encoding failure')

    with monkeypatch.context() as patch:
        patch.setattr(getattr(cache, target), 'dump_json', fail)
        assert not manager.refresh(session)['mods']
    assert manager.get_snapshot('mods') is old and manager.get_references() == refs
    with manager.stats_store.write_transaction() as db:
        assert manager.stats_store.get_summaries(db, [1], kind='mod')['threads'][1]['total_count'] == 6
    assert manager.refresh(session)['mods']
    assert projected(manager)[0]['total_count'] == 50 and json.loads(manager.get_references())[0]['name'] == '改名'


def test_modding_and_member_changes_and_withdrawal(session):
    session.execute(MEMBER.insert(), dict(uid=2, username='A', status=0))
    attach(session, 101, 1, tid=4)
    publish(session, fixture('1-main'), tid=4)
    manager = SnapshotCache()
    for status, name in [(0, 'A'), (0, 'B'), (1, '锁定'), (-1, '注销'), (None, '删除')]:
        session.execute(MEMBER.delete() if status is None else MEMBER.update().values(status=status, username=name))
        session.commit()
        assert manager.refresh(session)['mods'] and not projected(manager)
        work, = projected(manager, full=True)
        credit = work['authors'][0]
        assert credit['available'] is (status == 0)
        assert credit['username'] == (name if status == 0 else '用户已不可用（UID 2）')
        assert json.loads(manager.get_references())[0]['tid'] == 4
    session.get(ForumThread, 4).displayorder = -1
    session.commit()
    assert manager.refresh(session)['mods'] and manager.get_references() == b'[]'


@pytest.mark.parametrize('sql', [
    'UPDATE pre_forum_thread SET price=1', 'UPDATE pre_forum_thread SET readperm=11',
    "UPDATE pre_forum_forumfield SET viewperm='17' WHERE fid=42",
    'UPDATE pre_forum_post SET invisible=-2',
    'UPDATE pre_forum_post SET status=1',
    'UPDATE pre_common_usergroup SET allowvisit=0',
    'UPDATE pre_forum_typevar SET available=0 WHERE optionid=150',
    'DELETE FROM pre_forum_typevar WHERE optionid=150',
    "UPDATE pre_forum_typeoption SET protect='broken' WHERE identifier='releaseData'",
    "UPDATE pre_forum_post SET message='prefix[PaSsWoRd]secret[/password]'",
    "UPDATE pre_forum_forumfield SET threadsorts='broken'",
    """UPDATE pre_forum_forumfield SET threadsorts='a:1:{s:5:"types";a:1:{i:99;s:1:"x";}}'""",
    'UPDATE pre_forum_typeoptionvar SET expiration=1 WHERE optionid=150',
])
def test_guest_and_field_acl_never_reactivate_legacy_grants(games, sql):
    seed(games)
    assert games.get(ForumTypeOption, 150).expiration == 0
    games.execute(text(sql))
    games.commit()
    manager = SnapshotCache()
    assert all(manager.refresh(games).values())
    assert not projected(manager, full=True) and not projected(manager, 'games')
    assert not json.loads(manager.get_references()) and manager.get_response('games','games') == b'[]'
    assert not {1, 2} & {m['thread_meta']['tid'] for m in json.loads(manager.get_response('mods','mods_all'))}


def test_anonymous_first_post_masks_only_publisher(games):
    seed(games)
    manager = SnapshotCache()
    assert all(manager.refresh(games).values())
    before = {kind: projected(manager, kind) for kind in ('mods', 'games')}
    games.execute(FORUM_POST.update().values(anonymous=2))
    games.commit()
    assert all(manager.refresh(games).values())
    for kind in before:
        rows = json.loads(manager.get_response(kind, kind))
        assert rows and all(row['thread_meta']['uid'] == 0 for row in rows)
        assert projected(manager, kind) == before[kind]


def test_legacy_exact_keys_and_none():
    keys = sorted(LEGACY_DEPENDENCY_IDS)
    assert legacy_dependencies('  ' + ' \t '.join(keys) + ' others', '原样') == (
        [{'refId': k} for k in keys] + [{'text': '原样'}], False)
    assert legacy_dependencies('none', '') == ([], False)
    assert legacy_dependencies('none', 'MagicLib') == ([{'text': 'MagicLib'}], True)
    for bad in ('', 'others', 'magiclib', 'unknown'):
        assert legacy_dependencies(bad, '') == (None, True)


def test_handoff_converges_without_recounting_or_reading_stale_eav(games, monkeypatch):
    manager = SnapshotCache()
    attach(games, 201, 15)
    mod = fixture('1-main')
    mod['entries'][0]['files'][0]['aid'] = 201
    publish(games, mod)
    assert all(manager.refresh(games).values())
    plan = dict(batch='test', tid=1, token='a' * 32, revision=2, aids=[201])
    transfer(manager.stats_store, 'prepare', plan, confirmed=True)
    thread = games.get(ForumThread, 1)
    thread.fid, thread.sortid = 39, 9
    games.execute(FORUM_POST.update().where(FORUM_POST.c.tid == 1).values(fid=39))
    game = fixture('9-environments')
    game['entries'] = game['entries'][:1]
    game['entries'][0]['files'] = game['entries'][0]['files'][:1]
    publish(games, game)
    transfer(manager.stats_store, 'commit', plan, confirmed=True)
    games.get(ForumAttachment, 201).downloads = 19
    games.commit()
    with monkeypatch.context() as patch:
        patch.setattr(manager, '_fetch_mods', lambda _: None)
        assert manager.refresh(games) == {'mods': False, 'games': True}
        assert projected(manager)[0]['tid'] == projected(manager, 'games')[0]['tid'] == 1
    assert all(manager.refresh(games).values()) and not projected(manager)
    assert projected(manager, 'games')[0]['total_count'] == 19
    assert manager.get_references() == b'[]'
    with manager.stats_store.write_transaction() as db:
        assert manager.stats_store.get_summaries(db, [1], kind='mod')['threads'] == {}


@pytest.mark.parametrize('tid', [14961, 22029, 19430, 22378, 22112, 21060])
def test_migrated_game_examples(games, tid):
    # Synthetic #107 cases: thread credits, a multi-font release and moderated posts.
    games.add(ForumThread(tid=tid, fid=39, sortid=9, displayorder=-2 if tid == 22112 else 0,
        subject='示例', author='test', authorid=3, digest=0, recommends=0, heats=0, views=4))
    games.execute(FORUM_POST.insert(), dict(tid=tid, fid=39, pid=tid+100, first=1, invisible=0))
    games.commit()
    data = fixture('9-environments')
    data['entries'] = data['entries'][:1]
    entry = data['entries'][0]
    credit = 'Synthetic Team' if tid in (14961, 22029) else '独立作者'
    entry['authors'] = [{'text': credit}]
    entry['files'][1]['version'] = '字体 B' if tid == 19430 else '1.2.5'
    for aid in (201, 202):
        attach(games, aid, 1, tid=tid)
    publish(games, data, tid=tid)
    manager = SnapshotCache()
    assert manager.refresh(games)['games']
    if tid == 22112:
        assert not projected(manager, 'games')
        games.get(ForumThread, tid).displayorder = 0
        games.commit()
        assert manager.refresh(games)['games']
    work, = projected(manager, 'games')
    assert work['tid'] == tid and work['authors'] == [{'text': credit}]
    assert work['partitions'][0]['fileVersion'] == ('多版本' if tid == 19430 else '1.2.5')
    assert len(work['files']) == work['total_count'] == 2
    assert {c['platform'] for c in work['files'][0]['compatibilities']} == {'windows', 'macos', 'universal'}
    v1 = json.loads(manager.get_response('games', 'games'))[0]
    assert v1['game_author_names'] == [credit] and v1['game_download_count'] == 2


@pytest.mark.parametrize('sql', [
    'UPDATE pre_forum_attachment_7 SET price=1',
    'UPDATE pre_forum_attachment_7 SET readperm=20',
])
def test_download_acl_is_not_a_support_filter(session, sql):
    data = fixture('1-main')
    data['entries'][0]['allowDirectDownload'] = True
    attach(session, 101, 9)
    publish(session, data)
    session.execute(text(sql))
    session.commit()
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    work, = projected(manager)
    assert work['allowDirectDownload'] and work['files'][0]['downloadUrl'] is None
    assert work['total_count'] == 9


@pytest.mark.parametrize('sql', [
    "UPDATE pre_forum_forumfield SET getattachperm='17' WHERE fid=71",
    'UPDATE pre_common_usergroup_field SET allowgetattach=0 WHERE groupid=7',
])
def test_readable_mod_keeps_link_when_guests_cannot_download(session, sql):
    assert session.get(ForumThread, 4).fid == 71
    session.execute(text(sql))
    data = fixture('1-main')
    data['entries'][0]['allowDirectDownload'] = True
    attach(session, 101, 9, tid=4)
    publish(session, data, tid=4)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    work, = projected(manager, full=True)
    assert work['tid'] == 4
    assert work['files'][0]['downloadUrl'].endswith('action=moddownload&aid=101')


def test_legacy_and_uid_author_mods_refresh_together(session):
    session.execute(MEMBER.insert(), dict(uid=2, username='小星', status=0))
    attach(session, 101, 9, tid=4)
    publish(session, fixture('1-main'), tid=4)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    mods = {m['thread_meta']['tid']: m for m in json.loads(manager.get_response('mods', 'mods_all'))}
    assert mods[1]['mod_id'] == 'example'
    assert mods[4]['mod_author_names'][0] == '小星'
    work, = projected(manager, full=True)
    assert work['authors'][0] == dict(uid=2, username='小星', available=True, note='当前维护者')


def test_unselected_versions_excluded_without_losing_ledger_or_reviving_v1(session):
    data = fixture('1-main')
    entry = data['entries'][0]
    entry['gameVersions'] = ['modVersion_098x']
    entry['files'].append(dict(entry['files'][0], aid=102, gameVersions=['modVersion_0985x']))
    attach(session, 101, 1)
    attach(session, 102, 4)
    publish(session, data)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    work, = projected(manager)
    assert work['total_count'] == 5
    assert [f['aid'] for f in work['files']] == [101]
    assert work['files'][0]['gameVersions'] == work['gameVersions'] == ['modVersion_098x']
    entry['gameVersions'] = ['modVersion_097x']
    publish(session, data)
    assert manager.refresh(session)['mods'] and not projected(manager)
    v1 = next(m for m in json.loads(manager.get_response('mods', 'mods')) if m['thread_meta']['tid'] == 1)
    assert not v1['mod_releases'] and v1['mod_download_count'] == 5


def test_management_and_old_fields_never_enter_new_work(session, monkeypatch):
    for oid, key in [(36, 'modIndexComment'), (37, 'adminThreadComment'), (10, 'modDownloadUrl'),
                     (18, 'modDownloadCode'), (38, 'modIndexHidden')]:
        session.add(ForumTypeOption(optionid=oid, identifier=key, title=key, type='text', rules=''))
        session.add(ForumTypeOptionVar(tid=1, fid=46, sortid=1, optionid=oid, expiration=0, value='PRIVATE'))
    session.get(ForumTypeOptionVar, (1, 1, 46, 101)).value = 'PRIVATE'
    publish(session, fixture('1-main'))
    attach(session, 101, 5)
    manager = SnapshotCache()
    for only in (False, True):
        monkeypatch.setitem(cache.CONFIG['fossic'], 'release_data_only', only)
        assert manager.refresh(session)['mods']
        assert all(b'PRIVATE' not in value for value in manager.get_snapshot('mods').responses.values())
        work, = projected(manager)
        assert work['files'][0]['downloadUrl'] is None


def test_game_patches_are_independent_and_keep_v1_fields(games):
    data = fixture('9-environments')
    base, patch = data['entries']
    base['gameVersions'] = ['modVersion_098x']
    base['files'][1].update(format='self_extracting', compatibilities=[
        {'gameVersion': 'modVersion_098x', 'platform': 'linux'}])
    games.get(ForumThread, 20).dateline = NOW - 500
    for aid in (201, 202, 203):
        attach(games, aid, 1, tid=20, uploaded=0 if aid == 203 else NOW - 1)
    publish(games, data, tid=20)
    manager = SnapshotCache()
    assert manager.refresh(games)['games']
    main_work, fix = projected(manager, 'games')
    assert main_work['gameVersions'] == ['modVersion_098x'] and fix['gameVersions'] == patch['gameVersions']
    assert main_work['updateDate'] == NOW - 1 and fix['updateDate'] == NOW - 500
    assert len(main_work['files'][0]['compatibilities']) == 2
    games.delete(games.get(ForumAttachment, 201))
    games.commit()
    assert manager.refresh(games)['games']
    remaining, same_fix = projected(manager, 'games')
    assert same_fix == fix and [f['aid'] for f in remaining['files']] == [202]
    legacy, = json.loads(manager.get_response('games', 'games'))[0]['game_releases']
    assert legacy['attachment_id'] == 202 and legacy['package_type'] == 'self_extracting'
    assert not legacy['is_full_game'] and legacy['platform'] == 'linux'
    assert manager.get_references() == b'[]'


@pytest.mark.parametrize('sortid, missing', [(2, 'nameEn'), (2, 'sourceUrl'), (3, 'nameEn'),
                                            (3, 'sourceUrl'), (3, 'translators')])
def test_mod_source_gaps_excluded_from_v2_and_references(session, sortid, missing):
    data = fixture('2-hidden' if sortid == 2 else '3-mixed')
    main_entry = data['entries'][0]
    data['entries'] = [main_entry]
    if sortid == 2:
        del main_entry['translators']
    for file in main_entry['files']:
        attach(session, file['aid'], 3, tid=sortid)
    publish(session, data, tid=sortid)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    work, = projected(manager)
    assert work['sourceUrl'] and work['nameEn']
    assert bool(work['translators']) == (sortid == 3)
    del main_entry[missing]
    publish(session, data, tid=sortid)
    assert manager.refresh(session)['mods']
    assert not projected(manager) and manager.get_references() == b'[]'
