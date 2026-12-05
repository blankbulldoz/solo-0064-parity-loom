import json
from dataclasses import asdict

from . import reports
from .errors import conflict, invalid, missing
from .geometry import integer
from .journal import append


def create(view, indexes, limit):
    integer(limit, 1, len(indexes), '每批条带上限')
    row = view.db.execute('INSERT INTO sweeps (first, count, batch_limit, created_revision) VALUES (?, ?, ?, ?)',
                          (indexes.start, len(indexes), limit, view.revision()))
    detail = dict(sweep=row.lastrowid, first=indexes.start, count=len(indexes), limit=limit)
    return append(view, 'sweep', detail)


def task(view, identity):
    row = view.db.execute('SELECT * FROM sweeps WHERE id = ?', (identity,)).fetchone()
    if row is None:
        raise missing('未找到该巡检任务')
    return row


def marks(view, identity):
    rows = view.db.execute('SELECT stripe, batch, report FROM sweep_marks WHERE sweep = ?', (identity,))
    return {row['stripe']: dict(batch=row['batch'], report=row['report']) for row in rows}


def batches(view, identity):
    row = view.db.execute('SELECT COALESCE(MAX(batch), 0) FROM sweep_marks WHERE sweep = ?', (identity,))
    return row.fetchone()[0]


def normalize_focus(focus, first, count):
    chosen = []
    for item in focus or []:
        integer(item, first, first + count - 1, '重验条带')
        if item not in chosen:
            chosen.append(item)
    return chosen


def run_batch(view, geometry, media, identity, focus, budget):
    row = task(view, identity)
    first, count, limit = row['first'], row['count'], row['batch_limit']
    budget = limit if budget is None else integer(budget, 1, limit, '本批预算')
    focus = normalize_focus(focus, first, count)
    if len(focus) > budget:
        raise invalid('重验条带数超出本批预算')
    marked = marks(view, identity)
    covered = set(focus)
    fill = [index for index in range(first, first + count)
            if index not in marked and index not in covered][:budget - len(covered)]
    indexes = list(focus) + fill
    if not indexes:
        raise conflict('sweep_complete', '任务范围内的条带均已有观察，重验请指定 focus 条带')
    number = batches(view, identity) + 1
    report = reports.capture(view, geometry, media, indexes,
                             sweep=dict(id=identity, batch=number, focus=list(focus)))
    view.db.executemany('INSERT OR REPLACE INTO sweep_marks (sweep, stripe, batch, report) VALUES (?, ?, ?, ?)',
                        [(identity, index, number, report['id']) for index in indexes])
    observed = marked.keys() | set(indexes)
    outstanding = [index for index in range(first, first + count) if index not in observed]
    return append(view, 'sweep_batch', dict(sweep=identity, batch=number, report=report['id'], observed=indexes,
                                            focus=list(focus), states=report['summary'], done=not outstanding,
                                            pending=len(outstanding)))


def merged(view, identity):
    row = task(view, identity)
    first, count = row['first'], row['count']
    marked = marks(view, identity)
    rounds = batches(view, identity)
    stored = {}
    ids = sorted({mark['report'] for mark in marked.values()})
    if ids:
        placeholders = ', '.join('?' * len(ids))
        for record in view.db.execute(f'SELECT id, revision, evidence FROM reports WHERE id IN ({placeholders})',
                                      ids):
            stored[record['id']] = record
    members_now = [asdict(member) for member in view.members()]
    tokens = {stripe.index: stripe.token for stripe in view.stripes()}
    summary = dict(current=0, historical=0, pending=0, reverified=0)
    pending = []
    entries = []
    for index in range(first, first + count):
        mark = marked.get(index)
        if mark is None:
            pending.append(index)
            entries.append(dict(stripe=index, observation=None, **{'class': 'pending'}))
            summary['pending'] += 1
            continue
        record = stored[mark['report']]
        evidence = json.loads(record['evidence'])
        detail = next(item for item in evidence['stripes'] if item['stripe'] == index)
        causes = []
        if tokens.get(index) != detail['version']:
            causes.append('catalog')
        if members_now != evidence['members']:
            causes.append('topology')
        reverified = mark['batch'] == rounds
        entry = dict(stripe=index, reverified=reverified,
                     observation=dict(report=mark['report'], batch=mark['batch'], revision=record['revision'],
                                      state=detail['state'], version=detail['version'], invalid=detail['invalid']),
                     **{'class': 'historical' if causes else 'current'})
        if causes:
            entry['causes'] = causes
        summary['historical' if causes else 'current'] += 1
        summary['reverified'] += 1 if reverified else 0
        entries.append(entry)
    return dict(sweep=identity, first=first, count=count, limit=row['batch_limit'],
                created_revision=row['created_revision'], revision=view.revision(), batches=rounds,
                done=not pending, pending=pending, summary=summary, stripes=entries)


def listing(view):
    rows = view.db.execute('SELECT * FROM sweeps ORDER BY id DESC LIMIT 30')
    items = []
    for row in rows:
        observed, rounds = view.db.execute(
            'SELECT COUNT(*), COALESCE(MAX(batch), 0) FROM sweep_marks WHERE sweep = ?',
            (row['id'],)).fetchone()
        items.append(dict(sweep=row['id'], first=row['first'], count=row['count'], limit=row['batch_limit'],
                          created_revision=row['created_revision'], observed=observed, batches=rounds,
                          done=observed == row['count']))
    return items
