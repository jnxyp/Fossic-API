"""Same release fixtures as Discuz, with real forum shards and snapshot transactions."""
from copy import deepcopy
import json
import math
from pathlib import Path

import pytest

import cache
from cache import SnapshotCache
from dao import ModDAO
from game_releases import GameDAO
from mod_recommendation import entry_score
from tables import (ATTACHMENT_DETAILS, MEMBER, ForumAttachment, ForumThread,
                    ForumTypeOption, ForumTypeOptionVar, post_table)
from test_games import games
from test_mods_integration import session
from utils import date_string_to_timestamp

NOW = 1_800_000_000


def fixture(name):
    path = Path(__file__).parent / 'fixtures' / 'release-data' / 'v1' / 'valid' / (name+'.json')
    return json.loads(path.read_text(encoding='utf-8'))


def publish(session, data, tid=1):
    thread = session.get(ForumThread, tid)
    if not session.get(ForumTypeOption, 150):
        session.add(ForumTypeOption(optionid=150, identifier='releaseData', title='releaseData',
                                    type='textarea', rules=''))
    session.merge(ForumTypeOptionVar(tid=tid, fid=thread.fid, sortid=thread.sortid, optionid=150,
                                    expiration=0, value=json.dumps(data)))
    session.commit()


def attach(session, aid, count, tid=1, uploaded=NOW-300):
    session.add(ForumAttachment(aid=aid, tid=tid, pid=100+tid, downloads=count, tableid=7))
    session.execute(ATTACHMENT_DETAILS[7].insert(), dict(aid=aid, tid=tid, pid=100+tid,
        filename='new.zip', filesize=345, isimage=0, dateline=uploaded))
    session.commit()


def split():
    data = fixture('1-main')
    primary = data['entries'][0]
    primary['updateDate'] = '2020-02-29'
    secondary = deepcopy(primary)
    secondary.pop('updateDate')
    secondary.update(entryKey='addon', modId='Extra', allowDirectDownload=True)
    secondary['files'][0].update(aid=102, hidden=True)
    data['entries'].append(secondary)
    return data


def report(manager, kind='mods', tid=1):
    data = json.loads(manager.get_response(kind, 'entry_stats'))
    rows = {r['entry_key']: r for r in data['entries'] if r['tid'] == tid}
    return data['threads'][str(tid)], rows, data['unallocated'][str(tid)]


def test_hidden_grants_metadata_and_update_clock(session, monkeypatch):
    monkeypatch.setattr(cache.time, 'time', lambda: NOW)
    manager = SnapshotCache()
    data = split()
    a, b = data['entries']
    session.execute(MEMBER.insert(), dict(uid=2,username='作者',status=0))
    attach(session,101,100)
    attach(session,102,30)
    publish(session,data)
    dao = ModDAO(session)
    main = next(m for m in dao.get_all_mods() if m.thread_meta.tid == 1)
    assert main.mod_author_names[0] == '作者'
    assert main.mod_update_date == date_string_to_timestamp('2020-02-29')
    assert main.mod_releases[0].download_url is None
    assert len(dao.releases[1].observation(1).entries['main']) == 1
    assert dao.releases[1].files['addon'][0].download_url.endswith('aid=102')
    assert manager.refresh(session)['mods']
    thread, rows, _ = report(manager)
    assert thread['current_count'] == thread['total_count'] == 130
    assert rows['main']['update_at'] == date_string_to_timestamp('2020-02-29')
    assert rows['main']['recommendation_score'] == pytest.approx(math.log10(101))
    assert rows['main']['is_primary'] and rows['main']['source'] == 'original'
    assert not rows['addon']['is_primary'] and rows['addon']['indexed_at'] is None
    assert rows['addon']['recommendation_score'] == entry_score(30, NOW-300, now=NOW)
    legacy = next(m for m in json.loads(manager.get_response('mods','mods')) if m['thread_meta']['tid']==1)
    assert (legacy['mod_download_count'],legacy['mod_excluded_download_count']) == (130,30)
    assert legacy['mod_recommendation_score'] == rows['main']['recommendation_score']
    a.update(name='重命名', allowDirectDownload=True, dependencies=[dict(text='可选',note='新备注')])
    b.update(followMainDirectDownload=True, conflicts=[dict(refId='Other')])
    b['authors'][0]['note'] = '改变备注'
    b['files'][0]['hidden'] = False
    a['files'][0]['gameVersions'].reverse()
    for status in (0,-1,1):
        session.execute(MEMBER.update().values(username='新昵称',status=status))
        publish(session,data)
        assert manager.refresh(session)['mods']
        assert report(manager)[1] == rows
        current = next(m for m in ModDAO(session).get_all_mods() if m.thread_meta.tid == 1)
        assert current.mod_author_names[0] == ('新昵称' if not status else '用户已不可用（UID 2）')
    # A manual date wins until cleared, then use the latest file currently owned by the work.
    a['files'].append(dict(a['files'][0],aid=103))
    attach(session,103,0,uploaded=NOW-1)
    publish(session,data)
    assert manager.refresh(session)['mods'] and report(manager)[1] == rows
    a['files'].append(dict(a['files'][0],aid=104))
    attach(session,104,0,uploaded=NOW+1)
    publish(session,data)
    monkeypatch.setattr(cache.time, 'time', lambda: NOW+10)
    assert manager.refresh(session)['mods']
    assert report(manager)[1]['main'] == rows['main']
    a['updateDate'] = ''
    publish(session, data)
    assert manager.refresh(session)['mods']
    updated = report(manager)[1]
    assert updated['main']['update_at'] == NOW+1 and updated['addon']['update_at'] == NOW-300
    b['files'].append(a['files'].pop())
    publish(session,data)
    assert manager.refresh(session)['mods']
    moved = report(manager)[1]
    assert moved['main']['update_at'] == NOW-1 and moved['addon']['update_at'] == NOW+1
    a['updateDate'] = '2024-01-01'
    publish(session,data)
    assert manager.refresh(session)['mods']
    assert report(manager)[1]['main']['update_at'] == date_string_to_timestamp('2024-01-01')


def test_v1_original_without_english_name(session):
    data = fixture('1-main')
    assert 'nameEn' not in data['entries'][0]
    attach(session, 101, 1)
    publish(session, data)
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    for endpoint in ('mods', 'mods_all'):
        mods = json.loads(manager.get_response('mods', endpoint))
        assert any(m['thread_meta']['tid'] == 1 and m['mod_info_type'] == 'original' for m in mods)
        assert all(isinstance(m.get('mod_name_en', ''), str) for m in mods)


def test_bad_entry_veto_preserves_other_aids(session):
    manager = SnapshotCache()
    data = split()
    a, b = data['entries']
    a['allowDirectDownload'] = True
    a['files'].append(dict(a['files'][0],aid=103))
    for aid in (101,102,103):
        attach(session,aid,aid)
    publish(session,data)
    assert manager.refresh(session)['mods']
    b['files'] = [{'aid':'101', 'invalid':True}]
    session.get(ForumAttachment,101).downloads = 500
    publish(session,data)
    assert manager.refresh(session)['mods']
    thread, rows, excluded = report(manager)
    assert excluded['total_count'] == 101 and thread['total_count'] == 306
    assert rows['main']['current_count'] == rows['main']['total_count'] == 103
    assert rows['addon']['frozen'] and rows['addon']['current_count'] == 0
    assert rows['addon']['excluded_count'] == rows['addon']['total_count'] == 102
    assert sum(row['total_count'] for row in rows.values()) + excluded['total_count'] == thread['total_count']
    mod = next(m for m in ModDAO(session).get_all_mods() if m.thread_meta.tid == 1)
    assert {r.attachment_id for r in mod.mod_releases} == {103}
    assert all(r.download_url and r.download_count == 103 for r in mod.mod_releases)


@pytest.mark.parametrize('defect', ['none','index_pid','detail_pid','first','duplicate','wrong_fid',
                                    'blank','negative','image','shard','missing','invisible'])
def test_nonzero_post_shard_and_metadata(session, defect):
    attach(session,101,0)
    publish(session,fixture('1-main'))
    session.get(ForumThread,1).posttableid = 12
    table = post_table(12)
    table.create(session.connection(), checkfirst=True)
    post = dict(tid=1, fid=46, pid=101, first=1, invisible=0)
    if defect == 'first': post['first'] = 0
    if defect == 'wrong_fid': post['fid'] = 60
    if defect == 'invisible': post['invisible'] = -2
    session.execute(table.insert(), post)
    if defect == 'duplicate': session.execute(table.insert(), dict(post,pid=202))
    index = session.get(ForumAttachment,101)
    if defect == 'index_pid': index.pid = 999
    if defect == 'shard': index.tableid = 10
    if defect == 'negative': index.downloads = -1
    detail = ATTACHMENT_DETAILS[7]
    if defect == 'missing': session.execute(detail.delete())
    if defect == 'blank': session.execute(detail.update().values(filename='  '))
    if defect == 'detail_pid': session.execute(detail.update().values(pid=999))
    if defect == 'image': session.execute(detail.update().values(isimage=1))
    session.commit()
    dao = ModDAO(session)
    mods = dao.get_all_mods()
    if defect in ('first', 'duplicate', 'wrong_fid', 'invisible'):
        assert 1 not in dao.releases and all(m.thread_meta.tid != 1 for m in mods)
        return
    file = dao.releases[1].files['main'][0]
    assert file.download_count == (0 if defect == 'none' else None)
    assert bool(file.file_name) == (defect == 'none')


def test_game_environments_single_observation_and_failure_isolation(games, monkeypatch):
    data = fixture('9-environments')
    for aid in (201,202,203):
        attach(games,aid,aid,tid=20)
    publish(games,data,tid=20)
    dao = GameDAO(games)
    dao.get_all_games()
    assert len(dao.releases[20].observation(20).entries['main']) == 2
    manager = SnapshotCache()
    assert all(manager.refresh(games).values())
    thread, rows, _ = report(manager,'games',20)
    assert thread['total_count'] == thread['current_count'] == 606
    assert rows['main']['total_count'] == 403 and rows['fix']['total_count'] == 203
    assert all('recommendation_score' not in row for row in rows.values())
    assert json.loads(manager.get_response('games','games'))[0]['game_download_count'] == 606
    previous = manager.get_snapshot('games')
    games.get(ForumAttachment,201).downloads = 301
    games.commit()
    def fail(*args, **kwargs):
        raise ValueError('encoder')
    with monkeypatch.context() as patch:
        patch.setattr(cache.GAMES,'dump_json',fail)
        assert manager.refresh(games) == {'mods':True,'games':False}
    assert manager.get_snapshot('games') is previous
    with manager.stats_store.write_transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM game_download_attachment_stats').fetchone()[0] == 3
        assert manager.stats_store.get_summaries(db,kind='game')['threads'][20]['total_count'] == 606
    assert manager.refresh(games)['games'] and report(manager,'games',20)[0]['total_count'] == 706


def test_cutover_ignores_legacy_mappings_and_grants(games, monkeypatch):
    monkeypatch.setitem(cache.CONFIG['fossic'], 'release_data_only', True)
    mod = ModDAO(games).get_all_mods()[0]
    game = GameDAO(games).get_all_games()[0]
    assert mod.mod_releases is None and not mod.mod_allow_direct_download
    assert game.game_releases is None and not game.game_allow_direct_download


def test_no_mapping_date_fallback_and_freshness_boundary(session):
    session.get(ForumThread,2).dateline = NOW-111
    session.get(ForumTypeOptionVar,(2,2,60,105)).value = ''
    session.commit()
    mod = next(m for m in ModDAO(session).get_all_mods() if m.thread_meta.tid == 2)
    assert mod.mod_update_date == NOW-111
    assert entry_score(99, NOW-1296000, now=NOW) == 2
    assert entry_score(99, NOW-1295999, now=NOW) > 2
    assert entry_score(99, NOW+1, now=NOW) == 7
