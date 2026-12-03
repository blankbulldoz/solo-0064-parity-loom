import json

from .errors import missing


def append(view, kind, detail):
    revision = view.revision()
    cursor = view.db.execute('INSERT INTO receipts (revision, kind, detail) VALUES (?, ?, ?)',
                             (revision, kind, json.dumps(detail, ensure_ascii=False)))
    return dict(seq=cursor.lastrowid, revision=revision, kind=kind, detail=detail)


def decode(row):
    return dict(seq=row[0], revision=row[1], kind=row[2], detail=json.loads(row[3]))


def since(view, after, limit):
    rows = view.db.execute('SELECT * FROM receipts WHERE seq > ? ORDER BY seq LIMIT ?', (after, limit))
    items = [decode(row) for row in rows]
    return dict(items=items, next=items[-1]['seq'] if items else after)


def one(view, number):
    row = view.db.execute('SELECT * FROM receipts WHERE seq = ?', (number,)).fetchone()
    if row is None:
        raise missing('未找到该指令回执')
    return decode(row)
