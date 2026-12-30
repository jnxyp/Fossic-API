"""Exercise both ledgers, offline handoffs and recovery against real WAL databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from threading import Event

import pytest

from download_stats import DownloadStatsStore, FileObservation, ThreadObservation, SCHEMA
from download_transfer import transfer, main
from mod_index_time import observe_entry_index_times

NOW = 1_800_000_000
PLAN = dict(batch='release107', tid=1, revision=2, token='a'*32, stage='prepared',
            source=[46, 1, 0], target=[39, 9, 0], aids=[1, 3], registered=[1], targetAids=[1, 3])


def f(aid, count, version='v1'):
    return FileObservation(aid, count, version, version)


def collect(store, entries, kind='mod', now=NOW, conflicts=()):
    with store.write_transaction() as db:
        batch = [ThreadObservation(1, entries, set(conflicts))]
        current = store.apply_observations(db, batch, now=now, kind=kind)
        return store.get_summaries(db, [1], kind=kind, current=current, entries=[(1, k) for k in entries])


def counts(r, t):
    return dict(current_count=r, total_count=t, excluded_count=t-r)


def test_v1_reopen_and_old_writer(tmp_path):
    store = DownloadStatsStore(tmp_path / 'v1.db')
    with closing(sqlite3.connect(store.path, isolation_level=None)) as db:
        for stmt in SCHEMA:
            db.execute(stmt)
        db.execute('PRAGMA user_version=1')
        db.execute('CREATE TABLE mod_index_times(tid INTEGER PRIMARY KEY,indexed_at INTEGER)')
        db.execute('INSERT INTO mod_index_times VALUES(1,NULL),(2,123)')
        db.execute('INSERT INTO mod_download_totals VALUES(1,7,1,2)')
        db.execute("INSERT INTO mod_download_attachments VALUES(1,1,'v1','v1',7,1,2)")
        db.execute('INSERT INTO mod_download_attachment_stats VALUES(1,1,1,2,7,1,2)')
        def ddl():
            return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL"))
        original = ddl()
        store.initialize()
        assert db.execute('SELECT * FROM mod_entry_index_times ORDER BY tid').fetchall() == [
            (1,'main',None), (2,'main',123)]
        assert db.execute('SELECT * FROM mod_download_owners').fetchall() == [(1,1,'main','assigned',2)]
        collect(store, {'main': [], 'B': [f(1,7)]})
        db.execute('INSERT INTO mod_index_times VALUES(3,NULL)')
        db.execute('UPDATE mod_download_totals SET total_download_count=11 WHERE tid=1')
        db.execute("INSERT INTO mod_download_attachments VALUES(1,2,'v1','v1',4,2,3)")
        db.execute('INSERT INTO mod_download_attachment_stats VALUES(1,2,1,2,4,2,3)')
        for _ in range(2):
            store.initialize()
            assert db.execute('PRAGMA user_version').fetchone() == (1,)
            assert original.items() <= ddl().items()
            assert db.execute('SELECT * FROM mod_entry_index_times WHERE tid=3').fetchone() == (3,'main',None)
            assert dict(db.execute('SELECT attachment_id,entry_key FROM mod_download_owners')) == {1:'B',2:'main'}
        assert 'entry_key' not in ddl()['mod_download_attachment_stats']
    assert collect(store, {'main': [], 'B': []})['threads'][1] == counts(0,11)


@pytest.mark.parametrize('kind', ['mod','game'])
def test_entry_conservation(isolated_download_stats, kind):
    def apply(a, b, conflicts=()):
        entries = {'main': a}
        if b is not None:
            entries['B'] = b
        return collect(isolated_download_stats, entries, kind, conflicts=conflicts)
    assert apply([f(1,100),f(2,7)],None)['threads'][1] == counts(107,107)
    assert apply([f(1,100),f(1,100,'v2')],[f(3,30)])['threads'][1] == counts(130,137)
    moved = apply([], [f(1,100),f(3,30)])
    assert moved['entries'] == {(1,'main'): counts(0,7), (1,'B'): counts(130,130)}
    assert moved['threads'][1] == counts(130,137)
    assert apply([], [f(1,105),f(3,30)])['threads'][1] == counts(135,142)
    frozen = apply([f(1,110)], [f(1,111),f(3,0)])
    assert frozen['unallocated'][1] == counts(0,105)
    assert frozen['entries'][1,'B'] == counts(0,30)
    assert apply([], None)['unallocated'][1] == counts(0,135)
    assert apply([f(1,None)], [f(3,20)])['threads'][1] == counts(20,142)
    assert apply([f(1,107)], [f(3,30)])['entries'][1,'main'] == counts(107,114)
    assert apply([f(1,108)], [], [1])['unallocated'][1] == counts(0,107)


def test_index_baseline_split_and_modding(isolated_download_stats):
    with isolated_download_stats.write_transaction() as db:
        def observe(entries, formal, now):
            return observe_entry_index_times(db, entries, formal, now=now)
        observe({1:['main'], 2:['main']}, [1], NOW)
        assert not db.execute('SELECT 1 FROM mod_entry_index_times WHERE tid=2').fetchone()
        result = observe({1:['main','b'], 2:['main']}, [1,2], NOW+1)
        assert result == {(1,'main'):None, (1,'b'):None, (2,'main'):NOW+1}
        assert observe({2:['main','b']}, [2], NOW+2)[2,'b'] == NOW+1
        assert observe({2:['b','main']}, [], NOW+3)[2,'b'] == NOW+1


def run(store, command, plan=PLAN, **opts):
    return transfer(store, command, plan, confirmed=True, **opts)


def test_handoff_interrupted_and_late_writer(isolated_download_stats, monkeypatch):
    import download_transfer
    store = isolated_download_stats
    collect(store, {'main':[f(1,100),f(2,7)]})
    ready, resume = Event(), Event()
    def stale_refresh():
        batch = {'main':[f(1,999)]}
        ready.set()
        assert resume.wait(15)
        return collect(store, batch, 'mod')
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(stale_refresh)
        assert ready.wait(5)
        try:
            assert run(store,'plan')['phase'] == 'plan'
            with pytest.raises(ValueError, match='confirmation'):
                transfer(store,'prepare',PLAN)
            ack = run(store,'prepare')
            assert ack == run(store,'prepare') == run(store,'verify')
            assert ack['phase'] == 'frozen' and ack['direction'] == 'forward'
            assert ack['highWater'] == {'1':100, '3':0} and ack['aids'] == [1,3]
            assert ack['entryKey'] == 'main' and ack['singleOwner'] and ack['moderatorConfirmed']
            assert len(ack['items']) == 3 and ack['token'] == PLAN['token']
            assert collect(store, {'main':[f(1,200)]})['threads'][1] == counts(0,107)
            assert not collect(store, {'main':[f(1,200)]}, 'game')['threads']
            with pytest.raises(ValueError, match='identity'):
                run(store,'commit',dict(PLAN,token='bad'))
            with pytest.raises(ValueError, match='aids'):
                run(store,'commit',dict(PLAN,aids=[1]))
            copy = download_transfer._copy
            def fail(*args):
                copy(*args)
                raise RuntimeError('crash before settlement')
            with monkeypatch.context() as patch:
                patch.setattr(download_transfer,'_copy',fail)
                with pytest.raises(RuntimeError):
                    run(store,'commit')
            assert run(store,'verify') == ack
            settled = run(store,'commit')
            assert settled['phase'] == 'settled' and settled == run(store,'commit')
        finally:
            resume.set()
        assert pending.result()['threads'] == {}
    assert collect(store, {'main':[f(1,105),f(3,9)]}, 'game', NOW+86400)['threads'][1] == counts(114,121)
    assert run(store,'verify') == settled
    reverse = run(store,'reverse')
    assert reverse == run(store,'reverse') and reverse['highWater'] == {'1':105,'3':9}
    assert reverse['direction'] == 'reverse' and reverse['phase'] == 'frozen'
    assert collect(store, {'main':[f(1,700)]}, 'game')['threads'][1] == counts(0,121)
    assert not collect(store, {'main':[f(1,700)]})['threads']
    assert run(store,'commit',reverse=True) == run(store,'verify',reverse=True)
    assert not collect(store, {'main':[f(1,700)]}, 'game')['threads']
    assert collect(store, {'main':[f(1,106)]}, now=NOW+86401)['threads'][1] == counts(106,122)
    with store.write_transaction() as db:
        assert not store.get_summaries(db,kind='game')['threads']
        assert db.execute('SELECT total_download_count FROM game_download_totals').fetchone()[0] == 121
        assert db.execute('SELECT COUNT(*) FROM mod_download_attachment_stats WHERE attachment_id=1').fetchone()[0] == 2


def test_cli_abort_and_retry(isolated_download_stats, tmp_path, monkeypatch, capsys):
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps(PLAN), encoding='utf-8')
    def cli(action):
        monkeypatch.setattr('sys.argv', ['download_transfer', action, '--db', str(isolated_download_stats.path),
                                       '--plan', str(plan), '--moderator-confirmed'])
        main()
        return json.loads(capsys.readouterr().out)
    assert cli('prepare')['phase'] == 'frozen'
    assert cli('abort') == cli('abort')
    assert collect(isolated_download_stats, {'main':[f(1,9)]})['threads'][1] == counts(9,9)
    with pytest.raises(ValueError):
        cli('commit')
    with pytest.raises(ValueError, match='token'):
        cli('prepare')
    retry = dict(PLAN, token='b'*32, aids=[1, 4], revision=3)
    plan.write_text(json.dumps(retry), encoding='utf-8')
    assert cli('plan')['highWater'] == {'1':9, '4':0}
    assert run(isolated_download_stats, 'abort')['phase'] == 'aborted'
    frozen = cli('prepare')
    assert frozen == cli('prepare') and frozen['token'] == retry['token']
    assert frozen['highWater'] == {'1':9, '4':0} and len(frozen['items']) == 2
    for action in ('prepare', 'commit', 'abort'):
        with pytest.raises(ValueError, match='identity'):
            run(isolated_download_stats, action, dict(retry, token=PLAN['token']))
    settled = cli('commit')
    assert settled['phase'] == 'settled' and settled['highWater'] == frozen['highWater']
    assert settled == cli('verify')


def test_backup_reconciles_each_attachment_and_preserves_handoff(isolated_download_stats, tmp_path):
    store = isolated_download_stats
    backup = tmp_path / 'restored.db'
    with closing(store._connect()) as keeper:
        collect(store, {'main':[f(1,4),f(2,7)]})
        run(store,'prepare')
        run(store,'commit')
        collect(store, {'main':[f(1,9)]},'game')
        assert Path(str(store.path)+'-wal').stat().st_size > 0
        store.backup_to(backup)
        before = backup.read_bytes()
        # Same thread total, wrong distribution: a thread-only check would miss it.
        keeper.execute('''UPDATE game_download_attachment_stats SET download_increment=
            download_increment+CASE attachment_id WHEN 1 THEN 1 ELSE -1 END''')
        with pytest.raises(ValueError, match='reconcile'):
            store.backup_to(backup)
        assert backup.read_bytes() == before
    restored = DownloadStatsStore(backup)
    restored.initialize()
    assert run(restored,'verify')['phase'] == 'settled'
    assert collect(restored, {'main':[f(1,9)]},'game')['threads'][1] == counts(9,16)
    assert not collect(restored, {'main':[f(1,109)]})['threads']


def test_contradictory_counts_are_not_selectively_accepted(isolated_download_stats):
    store = isolated_download_stats
    collect(store, {'main':[f(1,100)]})
    result = collect(store, {'main':[f(1,120),f(1,111,'v2'),f(3,5)]})
    assert result['threads'][1] == counts(5,105)
    assert result['entries'][1,'main'] == counts(5,105)
    assert not collect(store, {'main':[f(1,150)]}, 'game')['threads']


def test_transfer_requires_stable_source_and_single_owner(isolated_download_stats):
    store = isolated_download_stats
    collect(store, {'main':[], 'addon':[f(1,10)]})
    with pytest.raises(ValueError, match='single main'):
        run(store,'prepare')
    collect(store, {'main':[f(1,10)]})
    run(store,'prepare')
    with store.write_transaction() as db:
        db.execute('UPDATE mod_download_totals SET total_download_count=11')
        db.execute('UPDATE mod_download_attachments SET counted_download_count=11')
        db.execute('UPDATE mod_download_attachment_stats SET download_increment=11')
    with pytest.raises(ValueError, match='high water changed'):
        run(store,'commit')
