from collections import Counter
from dataclasses import asdict
import json

from .errors import missing
from .probe import inspect_stripe


def capture(view, geometry, media, indexes):
    members = view.members()
    revision = view.revision()
    stripes = [inspect_stripe(geometry, media, members, index, view.stripe(index)) for index in indexes]
    evidence = dict(first=indexes.start, count=len(indexes), members=[asdict(member) for member in members],
                    summary=dict(Counter(stripe['state'] for stripe in stripes)), stripes=stripes)
    row = view.db.execute('INSERT INTO reports (revision, evidence) VALUES (?, ?)',
                          (revision, json.dumps(evidence, ensure_ascii=False)))
    return dict(id=row.lastrowid, revision=revision, **evidence)


def list_reports(view):
    rows = view.db.execute('SELECT * FROM reports ORDER BY id DESC LIMIT 30')
    items = []
    for row in rows:
        evidence = json.loads(row['evidence'])
        items.append(dict(id=row['id'], revision=row['revision'], first=evidence['first'],
                          count=evidence['count'], summary=evidence['summary']))
    return items


def one_report(view, identity):
    row = view.db.execute('SELECT * FROM reports WHERE id = ?', (identity,)).fetchone()
    if row is None:
        raise missing('未找到该巡检报告')
    return dict(id=row['id'], revision=row['revision'], **json.loads(row['evidence']))
