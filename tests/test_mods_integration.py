import json

import pytest
from fastapi.testclient import TestClient
from phpserialize import dumps
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

import main
from cache import snapshot_cache, SnapshotCache
from dao import ModDAO
from tables import ForumThread, ForumTypeOption, ForumTypeOptionVar
from tables import ForumAttachment, ATTACHMENT_DETAILS, FORUM_POST
from models import ModRelease
from rating_fixtures import create_rating_schema
from sqlalchemy import event
from sqlalchemy.exc import OperationalError


def rules(choices):
    return dumps({'choices': choices}).decode('utf-8')


@pytest.fixture
def session():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        create_rating_schema(session)
        definitions = {
            9: ('modVersion', rules('modVersion_098x=0.98')),
            13: ('modSafeRm', rules('1=是\r\n2=否')),
            19: ('modDependency', rules('1=其它')),
            12: ('modType', rules('utility=工具')),
            29: ('modLanguage', rules('zh=中文')),
            39: ('modReleaseFilesMapping', ''),
            42: ('modAllowDirectDownload', rules('1=是\r\n2=否')),
        }
        fields = {'modID': 'example', 'modName_cn': '测试', 'modName_en': 'Test',
                  'modReleaseVersion': 'legacy version', 'modShortDes': 'description',
                  'modUpdateDate': '2026-09-12'}
        for i, (identifier, _) in enumerate(fields.items(), 100):
            definitions[i] = (identifier, '')
        session.add_all([ForumTypeOption(optionid=i, identifier=name, title=name, type='text', rules=r)
                         for i, (name, r) in definitions.items()])
        # Include all three model variants and every existing SQL exclusion.
        cases = [(46, 1, 0), (60, 2, 0), (78, 3, 0), (71, 1, 0),
                 (99, 1, 0), (46, 1, -1), (46, 0, 0)]
        for tid, (fid, sortid, displayorder) in enumerate(cases, 1):
            session.add(ForumThread(tid=tid, fid=fid, sortid=sortid, author='author',
                                    authorid=1, subject='test', digest=0, recommends=0, heats=28, views=1000,
                                    displayorder=displayorder))
            session.execute(FORUM_POST.insert(), dict(tid=tid, fid=fid, pid=100+tid, first=1, invisible=0))
            values = {**fields, 'modType': 'utility', 'modVersion': 'modVersion_098x',
                      'modSafeRm': '1', 'modLanguage': 'zh'}
            if tid != 2:
                values['modReleaseFilesMapping'] = 'broken' if tid == 3 else json.dumps([
                    {'aid': 123, 'gameVersion': 'modVersion_098x', 'modVersion': '1.2'},
                    {'aid': 456, 'gameVersion': 'invalid', 'modVersion': '1.2'},
                ])
                values['modAllowDirectDownload'] = '1' if tid == 1 else '2'
            for optionid, (name, _) in definitions.items():
                if name in values:
                    session.add(ForumTypeOptionVar(sortid=sortid, tid=tid, fid=fid,
                                                  optionid=optionid, expiration=0, value=values[name]))
        session.commit()
        session.execute(ATTACHMENT_DETAILS[0].insert(), [
            dict(aid=aid, tid=tid, pid=100+tid, filename='test.zip', filesize=10, isimage=0)
            for aid, tid in [(123, 1), (124, 1), (125, 4)]])
        session.commit()
        yield session
    engine.dispose()


def test_dao_models_and_existing_filters(session):
    mods = ModDAO(session).get_all_mods()
    assert [m.thread_meta.tid for m in mods] == [1, 2, 3, 4]
    assert [m.mod_info_type.value for m in mods] == ['original', 'reposted', 'translated', 'original']
    assert all(m.mod_version == 'legacy version' for m in mods)
    assert [m.mod_allow_direct_download for m in mods] == [True, False, False, False]
    assert [r.attachment_id for r in mods[0].mod_releases] == [123]
    assert mods[1].mod_releases is None
    assert mods[2].mod_releases is None


@pytest.mark.parametrize('value, expected', [
    ('lw_lazylib\tMagicLib', ['LazyLib', 'MagicLib']),
    ('MagicLib lw_lazylib', ['LazyLib', 'MagicLib']),
    ('  MagicLib\t\tothers \r\n lw_lazylib  MagicLib ', ['LazyLib', 'MagicLib']),
    ('MagicLib', ['MagicLib']),
    ('', []),
    (' \t ', []),
])
def test_dependency_checkbox_whitespace(session, value, expected):
    session.get(ForumTypeOption, 19).rules = rules('lw_lazylib=LazyLib\r\nMagicLib=MagicLib\r\nothers=其它')
    session.add(ForumTypeOptionVar(sortid=1, tid=1, fid=46, optionid=19, expiration=0, value=value))
    session.commit()
    assert ModDAO(session).get_all_mods()[0].mod_dependency_names == expected


@pytest.mark.parametrize('value', ['', '0', '2', 'true', 'yes', 'unknown', '1'])
def test_direct_download_choices(session, value):
    option = session.get(ForumTypeOptionVar, (1, 1, 46, 42))
    option.value = value
    session.commit()
    assert ModDAO(session).get_all_mods()[0].mod_allow_direct_download is (value == '1')


@pytest.mark.parametrize('value', ['', 'broken', 'a:0:{}'])
def test_invalid_choices_fail_closed(session, value):
    option = session.get(ForumTypeOption, 42)
    option.rules = value
    session.commit()
    assert ModDAO(session).get_all_mods()[0].mod_allow_direct_download is False


def test_route_snapshot_views_and_refresh(session, monkeypatch):
    monkeypatch.setattr(main, 'refresh_cache', lambda: snapshot_cache.refresh(session))
    with TestClient(main.app) as client:
        first = client.get('/mods')
        assert first.status_code == 200
        assert 'x-fastapi-cache' not in first.headers
        data = first.json()
        assert client.get('/mods').json() == data
        assert [m['thread_meta']['fid'] for m in data] == [46, 60, 78]
        assert data[0]['mod_releases'][0]['game_version'] == '0.98'
        assert data[0]['mod_releases'][0]['download_count'] is None
        assert all(m['thread_meta']['title'] == 'test' for m in data)
        assert not {'heats', 'recommend_weight'} & data[0]['thread_meta'].keys()
        assert data[0]['thread_meta']['views'] == 1000
        assert data[1]['mod_releases'] is None
        assert data[1]['mod_allow_direct_download'] is False
        hit = client.get('/mods')
        assert hit.content == first.content
        assert hit.json() == data
        all_mods = client.get('/mods?include_modding=true')
        assert [m['thread_meta']['fid'] for m in all_mods.json()] == [46, 60, 78, 71]
        assert client.get('/mods?include_modding=true').content == all_mods.content
        assert client.get('/mods?include_modding=false').json() == data
        assert client.get('/status').json()['cache']['status'] == 'ok'
        # A successful refresh immediately publishes all encoded Mod views.
        option = session.get(ForumTypeOptionVar, (1, 1, 46, 39))
        option.value = '[]'
        session.commit()
        assert snapshot_cache.refresh(session)['mods']
        refreshed = client.get('/mods')
        assert refreshed.content != first.content
        assert refreshed.json()[0]['mod_releases'] == []




@pytest.mark.parametrize('translators', ['', '译者甲,译者乙'])
def test_translators_survive_response_cache(session, monkeypatch, translators):
    session.add(ForumTypeOption(optionid=999, identifier='modTranslator', title='译者', type='text', rules=''))
    session.add(ForumTypeOptionVar(sortid=3, tid=3, fid=78, optionid=999, expiration=0, value=translators))
    session.commit()
    monkeypatch.setattr(main, 'refresh_cache', lambda: snapshot_cache.refresh(session))
    with TestClient(main.app) as client:
        first = client.get('/mods')
        second = client.get('/mods')
        assert 'x-fastapi-cache' not in first.headers
        assert second.content == first.content
        assert first.json() == second.json()
        translated = next(m for m in second.json() if m['thread_meta']['tid'] == 3)
        assert translated['mod_translator_names'] == (sorted(translators.split(',')) if translators else [])


def test_download_counts_skip_invalid_without_losing_valid(session):
    session.add_all([ForumAttachment(pid=101, aid=123, tid=1, downloads=620),
                     ForumAttachment(pid=101, aid=124, tid=1, downloads=0),
                     ForumAttachment(pid=101, aid=125, tid=999, downloads=900),
                     ForumAttachment(pid=101, aid=126, tid=1, downloads=-1)])
    option = session.get(ForumTypeOptionVar, (1, 1, 46, 39))
    option.value = json.dumps([{'aid': aid, 'gameVersion': 'modVersion_098x', 'modVersion': '1'}
                               for aid in [123, 124, 125, 126, 127, 123]])
    session.commit()
    mods = ModDAO(session).get_all_mods()
    assert [r.download_count for r in mods[0].mod_releases] == [620, 0, None, None, None, 620]
    # 另一个帖子的同一附件映射不能借用本帖计数。
    assert mods[3].mod_releases[0].download_count is None
    session.delete(session.get(ForumAttachment, 123))
    session.commit()
    assert [r.download_count for r in ModDAO(session).get_all_mods()[0].mod_releases] == [None, 0, None, None, None, None]


def test_download_file_details_and_author_switch(session):
    mod = ModDAO(session).get_all_mods()[0]
    mod.mod_releases = [ModRelease(attachment_id=aid, game_version_id='v', game_version='0.98', mod_version='1')
                        for aid in range(123, 130)]
    session.add_all([ForumAttachment(pid=101, aid=aid, tid=1 if aid != 128 else 9, downloads=0, tableid=2)
                     for aid in range(123, 129)])
    session.execute(ATTACHMENT_DETAILS[2].insert(), [
        dict(pid=101, aid=123, tid=1, filename='测试.zip', filesize=1024, isimage=0, dateline=1704067200),
        dict(pid=101, aid=125, tid=9, filename='跨帖.zip', filesize=1, isimage=0, dateline=1704067200),
        dict(pid=101, aid=126, tid=1, filename='图片.png', filesize=1, isimage=1, dateline=1704067200),
        dict(pid=101, aid=127, tid=1, filename='异常.zip', filesize=-1, isimage=0, dateline=1704067200),
        dict(pid=101, aid=128, tid=9, filename='其他帖子.zip', filesize=1, isimage=0, dateline=1704067200),
    ])
    session.commit()
    ModDAO(session).populate_download_counts([mod])
    release = mod.mod_releases[0]
    assert (release.file_name, release.file_size, release.download_count) == ('测试.zip', 1024, 0)
    assert release.uploaded_at == 1704067200
    assert release.download_url == 'https://www.fossic.org/forum.php?mod=misc&action=moddownload&aid=123'
    assert all(r.download_url is None and r.file_name is None and r.uploaded_at is None for r in mod.mod_releases[1:])
    mod.mod_allow_direct_download = False
    ModDAO(session).populate_download_counts([mod])
    assert release.download_url is None and release.file_name == '测试.zip'
    session.execute(ATTACHMENT_DETAILS[2].delete())
    session.commit()
    ModDAO(session).populate_download_counts([mod])
    assert release.file_name is None and release.file_size is None and release.uploaded_at is None


def test_file_detail_queries_batch_actual_shards(session):
    mod = ModDAO(session).get_all_mods()[0]
    mod.mod_releases = [ModRelease(attachment_id=aid, game_version_id='v', game_version='0.98', mod_version='1')
                        for aid in range(1, 503)]
    session.add_all([ForumAttachment(pid=101, aid=aid, tid=1, downloads=0, tableid=3 if aid <= 501 else 9)
                     for aid in range(1, 503)])
    session.commit()
    queries = []
    def record(conn, cursor, statement, parameters, context, executemany):
        queries.append((statement, parameters))
    event.listen(session.bind, 'before_cursor_execute', record)
    try:
        ModDAO(session).populate_download_counts([mod])
        assert [len(params) for _, params in queries] == [500, 2, 500, 1, 1]
        assert 'pre_forum_attachment_3' in queries[2][0]
        assert 'pre_forum_attachment_9' in queries[4][0]
    finally:
        event.remove(session.bind, 'before_cursor_execute', record)


def test_file_metadata_survives_response_cache(session, monkeypatch):
    session.add(ForumAttachment(pid=101, aid=123, tid=1, downloads=42, tableid=2))
    session.execute(ATTACHMENT_DETAILS[2].insert(), dict(pid=101, aid=123, tid=1, filename='缓存.zip', filesize=0, isimage=0, dateline=1704067200))
    session.commit()
    monkeypatch.setattr(main, 'refresh_cache', lambda: snapshot_cache.refresh(session))
    with TestClient(main.app) as client:
        for _ in range(2):
            release = client.get('/mods').json()[0]['mod_releases'][0]
            assert release['file_name'] == '缓存.zip' and release['file_size'] == 0
            assert release['uploaded_at'] == 1704067200
            assert release['download_url'].endswith('action=moddownload&aid=123')


def test_attachment_queries_are_batched_and_deduplicated(session):
    mod = ModDAO(session).get_all_mods()[0]
    mod.mod_releases = [ModRelease(attachment_id=aid, game_version_id='v', game_version='0.98', mod_version='1')
                        for aid in range(1, 502)]
    mod.mod_releases += [mod.mod_releases[0]] * 10
    queries = []
    def record(conn, cursor, statement, parameters, context, executemany):
        queries.append((statement, parameters))
    event.listen(session.bind, 'before_cursor_execute', record)
    try:
        ModDAO(session).populate_download_counts([mod])
        assert len(queries) == 2
        assert [len(params) for _, params in queries] == [500, 1]
        assert all('pre_forum_attachment' in sql for sql, _ in queries)
        queries.clear()
        mod.mod_releases = []
        ModDAO(session).populate_download_counts([mod])
        mod.mod_releases = None
        ModDAO(session).populate_download_counts([mod])
        assert queries == []
    finally:
        event.remove(session.bind, 'before_cursor_execute', record)


def test_failed_attachment_refresh_preserves_snapshot(session, monkeypatch):
    import cache
    manager = SnapshotCache()
    assert manager.refresh(session)['mods']
    previous = manager.get_snapshot('mods')
    original_exec = session.exec
    def fail_attachment(statement, *args, **kwargs):
        if 'pre_forum_attachment' in str(statement):
            raise OperationalError('attachment query', {}, Exception('unavailable'))
        return original_exec(statement, *args, **kwargs)
    monkeypatch.setattr(session, 'exec', fail_attachment)
    monkeypatch.setattr(cache.time, 'sleep', lambda _: None)
    result = manager.refresh(session)
    assert result == {'mods': False, 'games': True}
    assert manager.get_snapshot('mods') is previous


def test_new_statistics_cached_without_request_sql(session, monkeypatch):
    session.add(ForumAttachment(pid=101, aid=123, tid=1, downloads=42))
    session.commit()
    monkeypatch.setattr(main, 'refresh_cache', lambda: snapshot_cache.refresh(session))
    with TestClient(main.app) as client:
        def reject_query(*args, **kwargs):
            raise AssertionError('访客请求不应访问数据库')
        with monkeypatch.context() as patch:
            patch.setattr(session, 'exec', reject_query)
            for _ in range(2):
                result = client.get('/mods').json()[0]
                assert result['mod_releases'][0]['download_count'] == 42
                assert not {'heats', 'recommend_weight'} & result['thread_meta'].keys()
                assert result['thread_meta']['views'] == 1000
        attachment = session.get(ForumAttachment, 123)
        attachment.downloads = 50
        session.add(attachment)
        session.commit()
        assert snapshot_cache.refresh(session)['mods']
        assert client.get('/mods').json()[0]['mod_releases'][0]['download_count'] == 50
        schema = client.get('/openapi.json').json()['components']['schemas']
        assert 'views' in schema['ThreadMeta']['properties']
        assert not {'heats', 'recommend_weight'} & schema['ThreadMeta']['properties'].keys()
        assert 'download_count' in schema['ModRelease']['properties']


@pytest.mark.parametrize('timestamp', [None, 0, -1])
def test_unknown_upload_date_preserves_download(session, timestamp):
    mod = ModDAO(session).get_all_mods()[0]
    mod.mod_releases = [ModRelease(attachment_id=123, game_version_id='v', game_version='0.98', mod_version='1')]
    session.add(ForumAttachment(pid=101, aid=123, tid=1, downloads=0, tableid=2))
    session.execute(ATTACHMENT_DETAILS[2].insert(), dict(pid=101, aid=123, tid=1, filename='测试.zip', filesize=1, isimage=0, dateline=timestamp))
    session.commit()
    ModDAO(session).populate_download_counts([mod])
    assert mod.mod_releases[0].uploaded_at is None
    assert mod.mod_releases[0].download_url is not None


def test_recommendation_preserves_payload_order_and_query_count(session, monkeypatch):
    import cache
    import math
    now = 1_789_142_400
    monkeypatch.setattr(cache.time, 'time', lambda: now)
    session.add(ForumAttachment(pid=101, aid=123, tid=1, downloads=99))
    session.commit()
    calls = []
    def record(*args):
        calls.append(1)
    event.listen(session.bind, 'before_cursor_execute', record)
    try:
        dao = ModDAO(session)
        source = dao.get_all_mods()
        dao.get_game_versions()
        dao.get_mod_languages()
        dao.get_mod_categories()
        baseline_count = len(calls)
        calls.clear()
        snapshot = SnapshotCache()._fetch_mods(session)
        assert len(calls) == baseline_count + 1  # Reuse guest ACL for the batch rating query.
    finally:
        event.remove(session.bind, 'before_cursor_execute', record)
    data = json.loads(snapshot.responses['mods_all'])
    expected = json.loads(cache.MODS.dump_json(source))
    assert [m['mod_info_type'] for m in data] == ['original', 'reposted', 'translated', 'original']
    for actual, old in zip(data, expected):
        score = actual.pop('mod_recommendation_score')
        old.pop('mod_recommendation_score')
        assert 'mod_download_counts_by_game_version' not in actual
        for key in ('mod_download_count', 'mod_excluded_download_count', 'mod_rating'):
            actual.pop(key)
            old.pop(key)
        assert actual == old
        assert math.isfinite(score) and score >= 0
        assert 'calculated_at' not in actual and 'mod_recommendation' not in actual
    assert json.loads(snapshot.responses['mods_all'])[0]['mod_recommendation_score'] == 7


def test_recommendation_openapi_schema():
    schema = main.app.openapi()['components']['schemas']
    for name in ['ModInfoOriginal', 'ModInfoTranslated', 'ModInfoReposted']:
        field = schema[name]['properties']['mod_recommendation_score']
        assert field['type'] == 'number' and field['minimum'] == 0
        assert '15' in field['description']
    assert 'mod_recommendation_score' not in schema['GameInfo']['properties']


@pytest.mark.parametrize('value', ['', ' ', '[]', 'broken', 'null'])
def test_mod_release_data_prevents_legacy_downloads(session, value):
    session.add(ForumTypeOption(optionid=50, identifier='releaseData', title='releaseData', type='textarea', rules=''))
    session.add(ForumTypeOptionVar(sortid=1, tid=1, fid=46, optionid=50, expiration=0, value=value))
    session.commit()
    result = [m for m in ModDAO(session).get_all_mods() if m.thread_meta.tid == 1]
    if value == '':
        assert result[0].mod_allow_direct_download and result[0].mod_releases
    else:
        assert result == []
