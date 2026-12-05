from contextlib import contextmanager
import json
import sqlite3

from .errors import conflict, missing
from .geometry import Geometry
from .records import Member, Stripe
from .schema import SCHEMA


class Catalog:
    def __init__(self, path, geometry=None):
        self.path = path
        if not path.is_file() and geometry is None:
            raise missing('没有阵列目录，请先指定几何创建')
        if geometry is not None:
            with self.connection() as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.executescript(SCHEMA)
        else:
            with self.connection() as db:
                db.executescript(SCHEMA)
        with self.transaction(write=geometry is not None) as view:
            row = view.db.execute('SELECT * FROM header WHERE id = 1').fetchone()
            if row is None:
                if geometry is None:
                    raise missing('阵列目录尚未初始化')
                view.db.execute('INSERT INTO header VALUES (1, 1, ?, ?, ?, 0)',
                                (geometry.members, geometry.stripes, geometry.block_bytes))
                view.db.executemany('INSERT INTO members VALUES (?, 0, \'online\')',
                                    [(slot,) for slot in range(geometry.members)])
                self.geometry = geometry
            else:
                if row['version'] != 1:
                    raise conflict('unsupported_format', '目录格式不受支持')
                self.geometry = Geometry(row['member_count'], row['stripe_count'], row['block_bytes'])
                if geometry is not None and self.geometry != geometry:
                    raise conflict('geometry_mismatch', '既有阵列的几何与启动参数不符')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA synchronous=FULL')
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self, *, write=False):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            try:
                yield View(db)
                db.commit()
            except BaseException:
                db.rollback()
                raise


class View:
    def __init__(self, db):
        self.db = db

    def revision(self):
        return self.db.execute('SELECT revision FROM header').fetchone()[0]

    def guard(self, expected):
        current = self.revision()
        if expected is not None and expected != current:
            raise conflict('stale_revision', '阵列修订已变化', current=current)
        return current

    def advance(self):
        self.db.execute('UPDATE header SET revision = revision + 1')
        return self.revision()

    def members(self):
        return [Member(*row) for row in self.db.execute('SELECT slot, epoch, state FROM members ORDER BY slot')]

    def set_member(self, member):
        self.db.execute('UPDATE members SET epoch = ?, state = ? WHERE slot = ?',
                        (member.epoch, member.state, member.slot))

    @staticmethod
    def stripe_record(row):
        return Stripe(row[0], row[1], row[2], tuple(json.loads(row[3])))

    def stripe(self, index):
        row = self.db.execute('SELECT * FROM stripes WHERE stripe = ?', (index,)).fetchone()
        return self.stripe_record(row) if row else None

    def stripes(self):
        return [self.stripe_record(row) for row in self.db.execute('SELECT * FROM stripes ORDER BY stripe')]

    def generations(self):
        return {(row[0], row[1]) for row in self.db.execute('SELECT stripe, token FROM generations')}

    def publish(self, stripe):
        self.db.execute('INSERT INTO generations VALUES (?, ?)', (stripe.index, stripe.token))
        self.db.execute('INSERT OR REPLACE INTO stripes VALUES (?, ?, ?, ?)',
                        (stripe.index, stripe.token, stripe.revision, json.dumps(stripe.digests)))

    def block_conditions(self, addresses):
        addresses = list(addresses)
        if not addresses:
            return {}
        marks = ','.join('?' for _ in addresses)
        current = dict(self.db.execute(
            f'SELECT lba, token FROM block_conditions WHERE lba IN ({marks})', addresses))
        return {lba: current.get(lba) for lba in addresses}

    def publish_conditions(self, tokens):
        self.db.executemany('INSERT OR REPLACE INTO block_conditions VALUES (?, ?)', tokens.items())
