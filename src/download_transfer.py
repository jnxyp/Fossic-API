"""Offline SQLite handoff. The operator moves the forum between frozen and settled."""
import argparse
import json
from pathlib import Path

from download_stats import DownloadStatsStore, active_tids


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _identity(plan):
    # #107 prepare output uses batch, revision, source/target tuples and a sorted aid list.
    batch, tid, token = plan['batch'], plan['tid'], plan['token']
    rev = plan.get('target_revision', plan.get('revision'))
    _require(type(tid) is int and tid > 0 and type(rev) is int and rev > 0,
             'Invalid thread or revision')
    transfer_id = plan.get('transfer_id', f'{batch}:{tid}')
    _require(all(isinstance(v, str) and v.strip() for v in (transfer_id, batch, token)),
             'Missing transfer identity')
    _require(plan.get('source_kind', 'mod') == 'mod' and plan.get('target_kind', 'game') == 'game'
             and plan.get('source_revision', rev-1) == rev-1 and plan.get('revision', rev) == rev,
             'Expected #107 Mod to game revision pair')
    aids = plan['aids']
    _require(isinstance(aids, list) and all(type(a) is int and a > 0 for a in aids)
             and aids == sorted(set(aids)), 'Expected unique sorted forum aids')
    return dict(transfer_id=transfer_id, tid=tid, batch=batch, token=token,
                source_kind='mod', target_kind='game', source_revision=rev-1, target_revision=rev)


def _levels(db, kind, tid):
    rows = db.execute(f"""SELECT a.attachment_id, a.counted_download_count, o.entry_key
        FROM {kind}_download_attachments a LEFT JOIN {kind}_download_owners o USING(tid,attachment_id)
        WHERE a.tid=?""", (tid,)).fetchall()
    _require(all(key == 'main' for _, _, key in rows), 'Manual review: not a single main owner')
    return {aid: count for aid, count, _ in rows}


def _check_archive(db, target, tid, levels, transfer_id, reverse):
    # Recheck at commit too: do not overwrite growth from an incompatible old writer.
    archived = _levels(db, target, tid)
    if reverse:
        previous = _items(db, transfer_id, 'forward')
    else:
        prior = db.execute("""SELECT transfer_id FROM release_download_transfers
            WHERE tid=? AND phase='reversed' ORDER BY rowid DESC LIMIT 1""", (tid,)).fetchone()
        previous = _items(db, prior[0], 'reverse') if prior else []
    _require(all(levels.get(aid, -1) >= h for aid, h in archived.items()) and
             all(archived.get(i['aid'], 0) == i['high_water'] for i in previous) and
             archived.keys() <= {i['aid'] for i in previous}, 'Target archive changed')


def _copy(db, source, target, tid):
    # A reverse handoff may update only a verified, frozen prefix. Keep the source archive.
    for suffix, identity in [('totals', 1), ('attachments', 2), ('attachment_stats', 3), ('owners', 2)]:
        table = f'{target}_download_{suffix}'
        columns = [r[1] for r in db.execute(f'PRAGMA table_info({table})')]
        updates = ','.join(f'{col}=excluded.{col}' for col in columns[identity:])
        db.execute(f'''INSERT INTO {table} SELECT * FROM {source}_download_{suffix} WHERE tid=?
            ON CONFLICT({','.join(columns[:identity])}) DO UPDATE SET {updates}''', (tid,))


def _items(db, transfer_id, direction):
    return [dict(r) for r in db.execute('''SELECT attachment_id AS aid,high_water,listed
        FROM release_download_transfer_items WHERE transfer_id=? AND direction=? ORDER BY attachment_id''',
        (transfer_id, direction))]


def _receipt(identity, direction, phase, items, confirmed):
    result = dict(identity)
    if direction == 'reverse':
        for field in ('kind', 'revision'):
            result['source_'+field], result['target_'+field] = identity['target_'+field], identity['source_'+field]
    return dict(result, direction=direction, phase=phase, entryKey='main', singleOwner=True,
                moderatorConfirmed=confirmed, items=items, aids=[v['aid'] for v in items if v['listed']],
                highWater={str(v['aid']): v['high_water'] for v in items if v['listed']})


def transfer(store, action, plan, *, confirmed=False, reverse=False):
    """Use the same original #107 prepare file for retries and both directions."""
    identity = _identity(plan)
    transfer_id, tid = identity['transfer_id'], identity['tid']
    reverse = reverse or action == 'reverse'
    direction = 'reverse' if reverse else 'forward'
    source, target = ('game', 'mod') if reverse else ('mod', 'game')
    prepared, settled = ('reverse_prepared', 'reversed') if reverse else ('prepared', 'committed')
    if action in ('prepare', 'reverse', 'commit', 'abort'):
        _require(confirmed is True, 'Moderator confirmation required')
    with store.write_transaction() as db:
        row = db.execute('SELECT * FROM release_download_transfers WHERE transfer_id=?',
                         (transfer_id,)).fetchone()
        stage = row['phase'] if row else None
        if stage == 'aborted' and not reverse and action in ('plan', 'prepare'):
            _require(row['tid'] == tid and row['batch'] == identity['batch'], 'Transfer identity changed')
            _require(row['token'] != identity['token'], 'New forum token required after abort')
            # Replace both the old freeze and its identity atomically with the new prepare.
            if action == 'prepare':
                db.execute('DELETE FROM release_download_transfer_items WHERE transfer_id=?', (transfer_id,))
                db.execute('DELETE FROM release_download_transfers WHERE transfer_id=?', (transfer_id,))
            stage = None
        elif row:
            _require(all(row[k] == v for k, v in identity.items()), 'Transfer identity changed')
            original = _items(db, transfer_id, 'forward')
            _require([i['aid'] for i in original if i['listed']] == plan['aids'], 'Forum aids changed')
        _require(not db.execute("""SELECT 1 FROM release_download_transfers WHERE tid=?
            AND transfer_id<>? AND phase NOT IN ('aborted','reversed')""", (tid, transfer_id)).fetchone(),
            'Conflicting transfer')
        if action == 'abort':
            aborted = 'committed' if reverse else 'aborted'
            _require(stage in (prepared, aborted), 'Cannot abort after settlement')
            if stage == prepared:
                db.execute('UPDATE release_download_transfers SET phase=? WHERE transfer_id=?',
                           (aborted, transfer_id))
                if reverse:
                    db.execute("DELETE FROM release_download_transfer_items WHERE transfer_id=? AND direction='reverse'",
                               (transfer_id,))
            return _receipt(identity, direction, 'aborted', [], True)
        _require(action in ('plan', 'prepare', 'reverse', 'commit', 'verify'), 'Invalid action')
        for kind in (source, target):
            store.get_summaries(db, [tid], kind=kind, archive=True)
        items = _items(db, transfer_id, direction)
        if stage == settled:
            levels = _levels(db, target, tid)
            archived = _levels(db, source, tid)
            _require(archived.keys() <= {i['aid'] for i in items} and
                     all(archived.get(i['aid'], 0) == i['high_water'] for i in items),
                     'Source archive changed')
            _require(tid in active_tids(db, target, [tid]) and tid not in active_tids(db, source, [tid])
                     and all(levels.get(i['aid'], 0) >= i['high_water'] for i in items),
                     'Invalid settled high water or active owner')
            return _receipt(identity, direction, 'settled', items, True)
        _require(stage in (prepared, 'committed' if reverse else None), 'Unexpected transfer stage')
        levels = _levels(db, source, tid)
        _check_archive(db, target, tid, levels, transfer_id, reverse)
        listed = set(plan['aids'])
        expected = [dict(aid=aid, high_water=levels.get(aid, 0), listed=int(aid in listed))
                    for aid in sorted(listed | levels.keys())]
        if stage != prepared:
            _require(action in ('plan', 'prepare', 'reverse'), 'Prepare first')
            if action == 'plan':
                return _receipt(identity, direction, 'plan', expected, False)
            if reverse:
                db.execute('UPDATE release_download_transfers SET phase=? WHERE transfer_id=?',
                           (prepared, transfer_id))
            else:
                db.execute('''INSERT INTO release_download_transfers VALUES(:transfer_id,:tid,:batch,:token,
                    :source_kind,:target_kind,:source_revision,:target_revision,'prepared')''', identity)
            db.executemany('INSERT INTO release_download_transfer_items VALUES(?,?,?,?,?)',
                [(transfer_id, direction, i['aid'], i['high_water'], i['listed']) for i in expected])
            items = expected
        _require(items == expected, 'Source high water changed during freeze')
        if action != 'commit':
            return _receipt(identity, direction, 'frozen', items, True)
        _copy(db, source, target, tid)
        db.execute('UPDATE release_download_transfers SET phase=? WHERE transfer_id=?', (settled, transfer_id))
        summary = store.get_summaries(db, [tid], kind=target)
        _require(_levels(db, target, tid) == levels and
                 summary['threads'].get(tid, {}).get('total_count', 0) == sum(levels.values()) and
                 tid not in active_tids(db, source, [tid]), 'Settlement does not reconcile')
        return _receipt(identity, direction, 'settled', items, True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['plan', 'prepare', 'commit', 'verify', 'abort', 'reverse'])
    parser.add_argument('--db', required=True, help='Initialized statistics database')
    parser.add_argument('--plan', type=Path, required=True, help='Original #107 prepare JSON')
    parser.add_argument('--reverse', action='store_true', help='Address the rollback handoff')
    parser.add_argument('--moderator-confirmed', action='store_true')
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding='utf-8-sig'))
    receipt = transfer(DownloadStatsStore(args.db), args.action, plan,
                       confirmed=args.moderator_confirmed, reverse=args.reverse)
    print(json.dumps(receipt, separators=(',', ':')))


if __name__ == '__main__':
    main()
