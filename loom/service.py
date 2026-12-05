from dataclasses import asdict
from pathlib import Path

from . import inventory, journal, rebuild, reports, topology
from .borrow import BorrowWorkflow, verify_sealed_record
from .catalog import Catalog
from .durability import ensure_directory
from .geometry import integer
from .layout import locate
from .media import Media
from .probe import inspect_stripe
from .readpath import read_blocks
from .repair import restore
from .writepath import write_blocks


class Array:
    def __init__(self, root, geometry=None):
        self.root = Path(root)
        if geometry is not None:
            ensure_directory(root)
        self.catalog = Catalog(root / 'loom.sqlite3', geometry)
        self.geometry = self.catalog.geometry
        self.media = Media(root / 'member-media', self.geometry.block_bytes)
        self._borrow = None

    @property
    def borrow(self):
        # 借片子系统按需创建：用 Array 仅搭建/写入外部源介质时，不得在源根
        # 下产生 borrow 进度目录；只有目标阵列的借片入口才初始化状态存储。
        if self._borrow is None:
            self._borrow = BorrowWorkflow(self.root, self.catalog, self.media)
        return self._borrow

    def orient(self):
        with self.catalog.transaction() as view:
            revision = view.revision()
            members = view.members()
            available = sum(member.state == 'online' for member in members)
            mode = ('healthy' if available == self.geometry.members else
                    'degraded' if available == self.geometry.width else 'limited')
            return dict(revision=revision, mode=mode, members=[asdict(member) for member in members],
                        geometry=asdict(self.geometry), written=len(view.stripes()), blocks=self.geometry.blocks,
                        logical_bytes=self.geometry.blocks * self.geometry.block_bytes)

    def map(self, first, count):
        indexes = self.geometry.bounds(first, count)
        with self.catalog.transaction() as view:
            revision = view.revision()
            current = {stripe.index: stripe.token for stripe in view.stripes()}
            return dict(revision=revision, stripes=[dict(index=index, version=current.get(index),
                         fragments=locate(self.geometry, index).roles()) for index in indexes])

    def read(self, start, count):
        return read_blocks(self.catalog, self.media, start, count)

    def write(self, start, blocks, expected):
        return write_blocks(self.catalog, self.media, start, blocks, expected)

    def change(self, action, *, member=None, stripe=None, budget=None, expected=None):
        with self.catalog.transaction(write=True) as view:
            view.guard(expected)
            if member is not None:
                integer(member, 0, self.geometry.members - 1, '成员编号')
            if action == 'offline':
                return topology.isolate(view, member)
            if action == 'reattach':
                return topology.reattach(view, self.media, member)
            if action == 'repair':
                integer(stripe, 0, self.geometry.stripes - 1, '条带编号')
                return restore(view, self.media, stripe, member)
            if action == 'begin':
                return rebuild.begin(view, member)
            if action == 'step':
                return rebuild.step(view, self.media, integer(budget, 1, 128, '重建预算'))
            if action == 'activate':
                return rebuild.activate(view, self.media)
            raise ValueError(f'unknown change: {action}')

    def probe(self, index):
        integer(index, 0, self.geometry.stripes - 1, '条带编号')
        with self.catalog.transaction() as view:
            revision = view.revision()
            result = inspect_stripe(self.geometry, self.media, view.members(), index, view.stripe(index))
            return dict(revision=revision, **result)

    def scrub(self, first, count):
        indexes = self.geometry.bounds(first, count)
        with self.catalog.transaction(write=True) as view:
            return reports.capture(view, self.geometry, self.media, indexes)

    def reports(self, identity=None):
        with self.catalog.transaction() as view:
            return reports.list_reports(view) if identity is None else reports.one_report(view, identity)

    def progress(self):
        with self.catalog.transaction() as view:
            return rebuild.progress(view, self.media)

    def events(self, after=0, limit=20, sequence=None):
        with self.catalog.transaction() as view:
            return journal.since(view, after, limit) if sequence is None else journal.one(view, sequence)

    def inventory(self):
        with self.catalog.transaction() as view:
            revision = view.revision()
            return dict(revision=revision, members=inventory.size_groups(view, self.media))

    # ---------------------------------------------------------- 借片恢复工作流
    def borrow_attach(self, source, stripe, address=None, label=None):
        return self.borrow.attach(source, stripe, address=address, label=label)

    def borrow_state(self, session_id):
        return self.borrow.state(session_id)

    def borrow_sessions(self):
        return dict(sessions=self.borrow.sessions())

    def borrow_scan(self, session_id, budget, stop_on_match=True):
        return self.borrow.scan(session_id, budget, stop_on_match=stop_on_match)

    def borrow_rejudge(self, session_id):
        return self.borrow.rejudge(session_id)

    def borrow_adopt(self, session_id, candidate):
        return self.borrow.adopt(session_id, candidate)

    def borrow_apply(self, session_id):
        return self.borrow.apply(session_id)

    def borrow_record(self, session_id=None):
        return self.borrow.record(session_id)

    def borrow_verify(self, session_id):
        return verify_sealed_record(self.borrow.record(session_id))
