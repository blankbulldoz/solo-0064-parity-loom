"""借片恢复：从拆下的只读演练介质（自带栅衡目录）逐次检索同一逻辑地址的历史字节。

工作流边界
----------
* 目标阵列仍是本工作台的 ``Array``（五成员示范），本模块只读取其当前目录与介质，
  并在操作者显式 ``apply`` 时把借到的证据片段与校验推导出的缺片写回目标当前版本。
* 源介质是另一份完整的栅衡状态根（三成员示范），有自己的 ``loom.sqlite3`` 目录、
  几何和成员文件。源目录全程以只读方式打开：目录库用 SQLite ``immutable=1``
  （或带 WAL 时的 ``mode=ro``），片段文件用 ``O_RDONLY``；本模块没有任何针对
  源根的写路径。
* 候选队列按源目录自己的写入回执谱系（发布先后）枚举数据片段，再补扫磁盘上的
  未登记片段；每次 ``scan`` 消耗操作者给定的候选读取额度，游标持久化，可续跑。
* 每个判定都绑定目标条带的当前版本 token 与各槽摘要。目标在暂停期间发布新条带
  版本时，已有判定/借片证据只凭摘要重新判断，不重复读取源介质；失效证据被隔离
  归档，``apply`` 会被拒绝。
* 最终封存的采用记录写明“哪份介质的哪个坐标片段被采用、证据副本在哪、其余缺片
  如何由异或方程与目录摘要证实”，并可用 ``examples.borrow_demo --verify-record``
  独立复核。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .codec import combine, digest
from .durability import ensure_directory, publish_file
from .errors import LoomError, conflict, invalid
from .geometry import Geometry, integer
from .journal import append
from .layout import locate
from .media import Media
from .probe import inspect_stripe

BORROW_DIRNAME = 'borrow'
SESSIONS_DIRNAME = 'sessions'
EVIDENCE_DIRNAME = 'evidence'
RECORDS_DIRNAME = 'records'
RECORD_LATEST_NAME = 'adoption-latest.json'
SESSION_PREFIX = 'bs-'
RECORD_PREFIX = 'br-'
SESSION_ID_RE = re.compile(r'^bs-[0-9a-f]{12}\Z')
FRAGMENT_NAME_RE = re.compile(r'^(\d{5})-([0-9a-f]{32})\.blk\Z$')
LANE_RE = re.compile(r'^member-(\d+)\Z$')
MAX_SCAN_BUDGET = 128
RECORD_SCHEMA = 'parity-loom-borrow-record/1'
SESSION_SCHEMA = 1

# 会话状态机
ATTACHED = 'attached'
PAUSED_QUOTA = 'paused_quota'
MATCH_FOUND = 'match_found'
BORROWED_VERIFIED = 'borrowed_verified'
BORROWED_UNVERIFIED = 'borrowed_unverified'
COMPLETED = 'completed'
SEARCH_EXHAUSTED = 'search_exhausted'
EVIDENCE_INVALIDATED = 'evidence_invalidated'


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def not_found(code, message, **details):
    return LoomError(404, code, message, **details)


def sha256_file(path):
    handle = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            handle.update(chunk)
    return handle.hexdigest()


def new_session_id():
    return SESSION_PREFIX + uuid4().hex[:12]


def new_record_id():
    return RECORD_PREFIX + uuid4().hex[:12]


def check_session_id(value):
    if not isinstance(value, str) or not SESSION_ID_RE.fullmatch(value):
        raise invalid('借片会话编号格式不正确')
    return value


class SourceMedium:
    """对一份外部只读栅衡介质的只读访问面。"""

    def __init__(self, root, label=None):
        self.root = Path(root).expanduser().resolve()
        self.catalog_path = self.root / 'loom.sqlite3'
        self.media_root = self.root / 'member-media'
        if not self.catalog_path.is_file():
            raise not_found('borrow_source_catalog',
                            '离线介质缺少自己的栅衡目录 loom.sqlite3，不能作为借片来源')
        if not self.media_root.is_dir():
            raise not_found('borrow_source_media', '离线介质缺少 member-media 成员目录')
        self.label = label or self.root.name
        self._geometry = None

    def connect_readonly(self):
        """以只读 URI 打开源目录库；绝不产生写入。

        干净拆卸的介质已 checkpoint 且无 WAL 侧车，使用 ``immutable=1``，
        SQLite 不会创建任何 wal/shm；若仍存在非空 WAL（介质未干净拆卸），
        退回 ``mode=ro`` 让 SQLite 自行以只读方式恢复读取。
        """
        wal = self.catalog_path.with_name('loom.sqlite3-wal')
        if wal.is_file() and wal.stat().st_size > 0:
            uri = self.catalog_path.as_uri() + '?mode=ro'
        else:
            uri = self.catalog_path.as_uri() + '?immutable=1'
        db = sqlite3.connect(uri, uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def geometry(self):
        if self._geometry is None:
            db = self.connect_readonly()
            try:
                row = db.execute(
                    'SELECT version, member_count, stripe_count, block_bytes '
                    'FROM header WHERE id = 1').fetchone()
            finally:
                db.close()
            if row is None or row['version'] != 1:
                raise conflict('borrow_source_format', '离线介质目录格式不受支持')
            self._geometry = Geometry(row['member_count'], row['stripe_count'],
                                      row['block_bytes'])
        return self._geometry

    def write_receipts(self):
        db = self.connect_readonly()
        try:
            rows = db.execute(
                "SELECT seq, detail FROM receipts WHERE kind = 'write' ORDER BY seq"
            ).fetchall()
        finally:
            db.close()
        result = []
        for row in rows:
            try:
                detail = json.loads(row['detail'])
            except (ValueError, TypeError):
                detail = {}
            result.append((row['seq'], detail))
        return result

    def current_tokens(self):
        db = self.connect_readonly()
        try:
            rows = db.execute('SELECT stripe, token FROM stripes').fetchall()
        finally:
            db.close()
        return {row['stripe']: row['token'] for row in rows}

    def resolve_path(self, slot, stripe, token):
        matches = list(self.media_root.glob(
            f'member-{slot:02}/epoch-*/{stripe:05}-{token}.blk'))
        return matches[0] if matches else None

    def read_candidate(self, candidate, block_bytes):
        """以 O_RDONLY 读取一个候选片段；返回 (观察状态, 字节或 None)。"""
        location = candidate.get('source', {})
        raw_path = location.get('path')
        path = Path(raw_path) if raw_path else self.resolve_path(
            location['member'], location['stripe'], location['token'])
        if path is None:
            return 'missing', None
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            return 'missing', None
        except OSError:
            return 'io_error', None
        try:
            with os.fdopen(descriptor, 'rb') as handle:
                data = handle.read(block_bytes + 1)
        except OSError:
            return 'io_error', None
        if len(data) != block_bytes:
            return 'bad_length', None
        return 'valid', data

    def manifest(self):
        """枚举介质根下全部文件的指纹，用于源介质只读/未改动举证。"""
        files = []
        tree = hashlib.sha256()
        for path in sorted(self.root.rglob('*'), key=lambda item: item.as_posix()):
            if not path.is_file():
                continue
            relative = path.relative_to(self.root).as_posix()
            fingerprint = sha256_file(path)
            stat = path.stat()
            files.append(dict(path=relative, sha256=fingerprint, size=stat.st_size,
                              mtime_ns=stat.st_mtime_ns))
            tree.update(relative.encode('utf-8'))
            tree.update(fingerprint.encode('ascii'))
            tree.update(str(stat.st_size).encode('ascii'))
        return dict(root=str(self.root), file_count=len(files),
                    tree_sha256=tree.hexdigest(), files=files)


def _candidate(ordinal, *, origin, source, member, stripe, token, role, lba,
               path, anchor, current_tokens, lineage_seq=None):
    same_address = lba is not None and lba == anchor
    exists = path is not None and path.is_file()
    size = path.stat().st_size if exists else None
    return dict(
        ordinal=ordinal,
        origin=origin,
        lineage_seq=lineage_seq,
        anchor_address=anchor,
        same_address=same_address,
        source=dict(
            medium=source.label,
            root=str(source.root),
            member=member,
            epoch=self_epoch(path) if path else None,
            stripe=stripe,
            token=token,
            role=role,
            lba=lba,
            path=str(path) if path else None,
            relative_path=path.relative_to(source.root).as_posix() if path else None,
        ),
        length=size,
        exists=exists,
        generation='current' if current_tokens.get(stripe) == token else 'historical',
        judgements=[],
        latest_verdict=None,
        latest_digest=None,
    )


def self_epoch(path):
    """从 member-NN/epoch-NNNNNN/ 文件路径解析物理代次编号。"""
    if path is None:
        return None
    for part in path.parts:
        if re.fullmatch(r'epoch-\d{6}', part):
            return int(part.split('-')[1])
    return None


def build_candidate_plan(source, anchor):
    """构造确定性的候选读取队列。

    主序列重放源目录 receipts 中每次写入发布的条带版本，按发布先后、条带内
    数据槽升序排列（逻辑字节只在数据片段上）；随后把磁盘上存在但目录谱系
    未覆盖的片段（含校验片）按路径排序补入，保证不漏检物理候选。
    """
    geometry = source.geometry()
    if type(anchor) is not int or not 0 <= anchor < geometry.blocks:
        raise invalid(f'借片锚点逻辑地址须在源介质 0..{geometry.blocks - 1} 内')
    current_tokens = source.current_tokens()
    plan = []
    seen_paths = set()

    for seq, detail in source.write_receipts():
        versions = detail.get('versions') or {}
        if not isinstance(versions, dict):
            continue
        for stripe_text, token in versions.items():
            try:
                stripe_index = int(stripe_text)
            except (TypeError, ValueError):
                continue
            if not (isinstance(token, str) and re.fullmatch(r'[0-9a-f]{32}', token)):
                continue
            if not 0 <= stripe_index < geometry.stripes:
                continue
            layout = locate(geometry, stripe_index)
            for offset, slot in enumerate(layout.data):
                lba = stripe_index * geometry.width + offset
                path = source.resolve_path(slot, stripe_index, token)
                if path is not None:
                    seen_paths.add(str(path))
                plan.append(_candidate(
                    len(plan), origin='catalog_lineage', source=source, member=slot,
                    stripe=stripe_index, token=token, role='data', lba=lba,
                    path=path, anchor=anchor, current_tokens=current_tokens,
                    lineage_seq=seq))

    media_root = source.media_root
    if media_root.is_dir():
        discovered = sorted(media_root.rglob('*.blk'), key=lambda p: p.as_posix())
        for path in discovered:
            if not path.is_file() or str(path) in seen_paths:
                continue
            match = FRAGMENT_NAME_RE.match(path.name)
            lane_match = LANE_RE.match(path.parent.parent.name) if path.parent.parent else path.parent
            if match is None or lane_match is None:
                continue
            stripe_index = int(match.group(1))
            token = match.group(2)
            slot = int(lane_match.group(1))
            role = 'unknown'
            lba = None
            if 0 <= stripe_index < geometry.stripes and 0 <= slot < geometry.members:
                layout = locate(geometry, stripe_index)
                if slot == layout.parity:
                    role = 'parity'
                elif slot in layout.data:
                    role = 'data'
                    lba = stripe_index * geometry.width + layout.data.index(slot)
            seen_paths.add(str(path))
            plan.append(_candidate(
                len(plan), origin='file_scan', source=source, member=slot,
                stripe=stripe_index, token=token, role=role, lba=lba,
                path=path, anchor=anchor, current_tokens=current_tokens))
    return plan


class BorrowStore:
    """借片会话状态、证据副本与封存记录的文件持久化（位于目标状态根内）。"""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.base = self.root / BORROW_DIRNAME
        self.sessions_dir = self.base / SESSIONS_DIRNAME
        self.evidence_dir = self.base / EVIDENCE_DIRNAME
        self.records_dir = self.base / RECORDS_DIRNAME
        ensure_directory(self.sessions_dir)
        ensure_directory(self.evidence_dir)
        ensure_directory(self.records_dir)

    def session_file(self, session_id):
        check_session_id(session_id)
        return self.sessions_dir / f'{session_id}.json'

    def save_session(self, state):
        path = self.session_file(state['session_id'])
        publish_file(path, json.dumps(state, ensure_ascii=False, indent=2).encode('utf-8'))
        return path

    def load_session(self, session_id):
        path = self.session_file(session_id)
        if not path.is_file():
            raise not_found('borrow_session_not_found', '借片会话不存在或进度文件已遗失',
                            session=session_id)
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
        except (ValueError, OSError) as error:
            raise conflict('borrow_session_corrupt', '借片进度文件无法读取',
                           session=session_id) from error
        if state.get('schema') != SESSION_SCHEMA or state.get('session_id') != session_id:
            raise conflict('borrow_session_corrupt', '借片进度文件版本或编号不符',
                          session=session_id)
        return state

    def list_sessions(self):
        items = []
        for path in sorted(self.sessions_dir.glob('bs-*.json')):
            try:
                state = json.loads(path.read_text(encoding='utf-8'))
            except (ValueError, OSError):
                continue
            items.append(dict(session_id=state.get('session_id'), status=state.get('status'),
                              stripe=state.get('target', {}).get('stripe'),
                              address=state.get('target', {}).get('address'),
                              source_label=state.get('source', {}).get('label'),
                              cursor=state.get('cursor', 0),
                              plan_size=len(state.get('plan', [])),
                              reads_total=state.get('reads_total', 0),
                              updated_at=state.get('updated_at'),
                              record_path=state.get('record', {}).get('path')))
        items.sort(key=lambda item: item.get('updated_at') or '', reverse=True)
        return items

    def evidence_file(self, session_id, ordinal, token):
        directory = self.evidence_dir / session_id
        ensure_directory(directory)
        return directory / f'{ordinal:04d}-{token}.blk'

    def save_record(self, record):
        session_id = record['session_id']
        path = self.records_dir / f'{session_id}.adoption.json'
        payload = json.dumps(record, ensure_ascii=False, indent=2).encode('utf-8')
        publish_file(path, payload)
        latest = self.records_dir / RECORD_LATEST_NAME
        publish_file(latest, payload)
        return path, latest

    def load_record(self, session_id=None):
        if session_id is None:
            path = self.records_dir / RECORD_LATEST_NAME
        else:
            check_session_id(session_id)
            path = self.records_dir / f'{session_id}.adoption.json'
        if not path.is_file():
            raise not_found('borrow_record_not_found', '尚无封存的借片采用记录')
        return json.loads(path.read_text(encoding='utf-8'))


def load_session(root, session_id):
    """供进程重启后直接续跑/复核的入口。"""
    return BorrowStore(Path(root)).load_session(session_id)


def classify_candidate(candidate_digest, candidate, snapshot):
    """把候选指纹对照目标当前条带摘要分类；返回判定 dict。"""
    match_slot = next((slot for slot in snapshot['missing']
                       if candidate_digest == snapshot['digests'][slot]), None)
    if match_slot is not None:
        verdict = 'match'
    elif candidate.get('same_address'):
        verdict = 'same_address_mismatch'
    else:
        verdict = 'other_address_mismatch'
    return dict(target_token=snapshot['token'], target_revision=snapshot['revision'],
                verdict=verdict, slot=match_slot, digest=candidate_digest)


class BorrowWorkflow:
    """借片恢复协调器：会话状态机 + 额度扫描 + 借片验证 + 封存记录。"""

    def __init__(self, root, catalog, media):
        self.root = Path(root).resolve()
        self.catalog = catalog
        self.media = media
        self.store = BorrowStore(self.root)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 目标快照
    def _read_target(self, stripe_index):
        geometry = self.catalog.geometry
        integer(stripe_index, 0, geometry.stripes - 1, '条带编号')
        with self.catalog.transaction() as view:
            revision = view.revision()
            stripe = view.stripe(stripe_index)
            members = view.members()
        if stripe is None:
            raise conflict('borrow_stripe_unpublished', '目标条带尚未发布，没有当前版本可对照',
                           stripe=stripe_index)
        observed = [self.media.inspect(member, stripe) for member in members]
        missing = [slot for slot, observation in enumerate(observed) if not observation.good]
        valid_payloads = {slot: observation.payload
                          for slot, observation in enumerate(observed) if observation.good}
        snapshot = dict(revision=revision, stripe=stripe_index, token=stripe.token,
                        digests=list(stripe.digests), missing=missing)
        return snapshot, stripe, members, observed, valid_payloads

    def _stuck_slots(self, state, snapshot):
        covered = set()
        match = state.get('match')
        if match and match.get('target_token') == snapshot['token'] and match.get('slot') is not None:
            covered.add(match['slot'])
        adoption = state.get('adoption')
        if adoption and adoption.get('active') and adoption.get('target', {}).get('token') == snapshot['token']:
            covered.add(adoption['target']['slot'])
            for item in adoption.get('remaining_verification', []):
                if item.get('match'):
                    covered.add(item['slot'])
        stuck = []
        for slot in snapshot['missing']:
            if slot in covered:
                continue
            stuck.append(dict(slot=slot,
                             expected_digest=snapshot['digests'][slot],
                             reason='尚无经摘要证实的借片或校验推导证据'))
        return stuck

    def _rejudge_against_target(self, state, snapshot, stripe_record=None,
                                members=None, observed=None):
        """目标版本变化后，对已有证据只凭指纹重新判定（不读取源介质）。

        已扫描候选的判定由其留存指纹对照新摘要重算；已借片证据若仍匹配新
        槽摘要则保留并重算其余缺片的方程验证，否则作废归档并要求重新借片。
        """
        previous = state.get('target', {})
        changed = previous.get('token') is not None and previous.get('token') != snapshot['token']
        summary = dict(version_changed=changed,
                       from_token=previous.get('token'), to_token=snapshot['token'],
                       from_revision=previous.get('revision'), to_revision=snapshot['revision'],
                       at=now_iso(), candidates_rejudged=0, evidence_invalidated=[])
        if changed:
            state.setdefault('version_events', []).append(dict(
                at=summary['at'], from_token=summary['from_token'], to_token=summary['to_token'],
                from_revision=summary['from_revision'], to_revision=summary['to_revision']))
            for candidate in state.get('plan', []):
                latest_digest = candidate.get('latest_digest')
                if not latest_digest or not candidate.get('judgements'):
                    continue
                judgement = classify_candidate(latest_digest, candidate, snapshot)
                judgement['rejudged'] = True
                candidate['judgements'].append(judgement)
                candidate['latest_verdict'] = judgement['verdict']
                summary['candidates_rejudged'] += 1
            match = state.get('match')
            if match and match.get('ordinal') is not None:
                candidate = state['plan'][match['ordinal']]
                judgement = classify_candidate(candidate['latest_digest'], candidate, snapshot)
                if judgement['verdict'] != 'match':
                    state['match'] = None
            adoption = state.get('adoption')
            if adoption and adoption.get('active'):
                evidence_digest = adoption['adopted_fragment']['sha256']
                slot = adoption['target']['slot']
                if evidence_digest != snapshot['digests'][slot]:
                    adoption['active'] = False
                    adoption['invalidated_at'] = now_iso()
                    adoption['invalidated_against_token'] = snapshot['token']
                    state.setdefault('invalidated_adoptions', []).append(adoption)
                    state['adoption'] = None
                    state['status'] = EVIDENCE_INVALIDATED
                    summary['evidence_invalidated'].append(dict(
                        ordinal=adoption['adopted_fragment']['candidate_ordinal'],
                        slot=slot, evidence_sha256=evidence_digest,
                        new_target_token=snapshot['token'],
                        new_expected_digest=snapshot['digests'][slot]))
                else:
                    # 证据内容在新版本中仍对应该槽：重跑其余缺片的方程验证。
                    new_status = self._recompute_adoption_verification(
                        adoption, snapshot, members, observed)
                    state['status'] = new_status
        # 只刷新版本相关字段，保留 attach 时写入的 root/geometry/stripe/address。
        target_meta = state.setdefault('target', {})
        target_meta.update(dict(revision=snapshot['revision'], stripe=snapshot['stripe'],
                                token=snapshot['token'], digests=snapshot['digests'],
                                missing=list(snapshot['missing']),
                                address=state.get('address', target_meta.get('address'))))
        state['updated_at'] = now_iso()
        state['stuck_slots'] = self._stuck_slots(state, snapshot)
        return summary

    def _recompute_adoption_verification(self, adoption, snapshot, members, observed):
        """借片在新版本仍有效时，用新目标幸存片段重算其余缺片的可恢复性。"""
        block_bytes = self.catalog.geometry.block_bytes
        slot = adoption['target']['slot']
        hex_payload = adoption['adopted_fragment'].get('hex')
        borrowed = bytes.fromhex(hex_payload) if hex_payload else \
            Path(adoption['evidence_copy']['absolute_path']).read_bytes()
        remaining = [s for s in snapshot['missing'] if s != slot]
        results = []
        if len(remaining) == 1 and members is not None and observed is not None:
            other = remaining[0]
            parts = []
            for member in members:
                if member.slot == slot:
                    parts.append(borrowed)
                elif member.slot == other:
                    continue
                else:
                    observation = observed[member.slot]
                    if not observation.good:
                        raise conflict('borrow_survivor_unreadable',
                                       '新版本下校验推导所需的幸存片段不可读',
                                       slot=member.slot, state=observation.state)
                    parts.append(observation.payload)
            predicted = combine(parts, block_bytes)
            matched = digest(predicted) == snapshot['digests'][other]
            results.append(dict(
                slot=other, method='xor_all_other_fragments',
                predicted_sha256=digest(predicted), predicted_hex=predicted.hex(),
                catalog_digest=snapshot['digests'][other], match=matched,
                recoverable=matched,
                basis=dict(borrowed_slot=slot,
                           survivor_slots=[m.slot for m in members
                                           if m.slot not in (slot, other)],
                           rejudged_against_token=snapshot['token'])))
        else:
            for other in remaining:
                results.append(dict(slot=other, method='xor_equation_underdetermined',
                                    match=False, recoverable=False,
                                    reason='仍有多个未知片段，单异或方程不能唯一确定'))
        adoption['remaining_verification'] = results
        adoption['verified'] = bool(results) and all(item.get('match') for item in results)
        adoption['target']['token'] = snapshot['token']
        adoption['target']['revision'] = snapshot['revision']
        adoption['target']['digests'] = list(snapshot['digests'])
        adoption['last_rejudged_at'] = now_iso()
        return BORROWED_VERIFIED if adoption['verified'] else BORROWED_UNVERIFIED

    # ------------------------------------------------------------------ 附加会话
    def attach(self, source, stripe, address=None, label=None):
        if not isinstance(source, str) or not source.strip() or len(source) > 4096:
            raise invalid('source 须为离线介质根目录路径')
        source_medium = SourceMedium(source, label=label)
        source_geometry = source_medium.geometry()
        target_geometry = self.catalog.geometry
        integer(stripe, 0, target_geometry.stripes - 1, '条带编号')
        if source_geometry.block_bytes != target_geometry.block_bytes:
            raise conflict('borrow_block_size_mismatch',
                           '源介质与目标阵列块大小不同，不能按同一逻辑块借片',
                           source_block_bytes=source_geometry.block_bytes,
                           target_block_bytes=target_geometry.block_bytes)
        snapshot, stripe_record, members, observed, _ = self._read_target(stripe)
        if not snapshot['missing']:
            raise conflict('borrow_nothing_missing',
                           '目标条带当前所有片段均有效，无需借片恢复', stripe=stripe)
        layout = locate(target_geometry, stripe)
        if address is None:
            data_addresses = [role['lba'] for role in layout.roles()
                              if role['role'] == 'data' and role['member'] in snapshot['missing']]
            if not data_addresses:
                raise conflict('borrow_anchor_unavailable',
                               '缺失槽均为校验槽，请显式指定要追溯的逻辑地址', stripe=stripe)
            address = min(data_addresses)
        if type(address) is not int or address < 0 or address >= target_geometry.blocks:
            raise invalid(f'逻辑地址须在 0..{target_geometry.blocks - 1} 内')
        if address // target_geometry.width != stripe:
            raise invalid('逻辑地址不属于所指定条带')
        if address >= source_geometry.blocks:
            raise invalid('锚点逻辑地址超出源介质逻辑容量，无法在源目录中对应')

        plan = build_candidate_plan(source_medium, address)
        if not plan:
            raise conflict('borrow_no_candidates', '源介质目录与成员树中没有可读取的候选片段')
        manifest_before = source_medium.manifest()
        session_id = new_session_id()
        state = dict(
            schema=SESSION_SCHEMA,
            session_id=session_id,
            status=ATTACHED,
            created_at=now_iso(),
            updated_at=now_iso(),
            address=address,
            target=dict(root=str(self.root), geometry=asdict_geometry(target_geometry),
                        stripe=stripe, address=address, revision=snapshot['revision'],
                        token=snapshot['token'], digests=snapshot['digests'],
                        missing=list(snapshot['missing']),
                        missing_states={str(slot): observed[slot].state
                                        for slot in snapshot['missing']}),
            source=dict(label=source_medium.label, root=str(source_medium.root),
                        catalog=str(source_medium.catalog_path),
                        geometry=asdict_geometry(source_geometry),
                        catalog_open='sqlite immutable=1 / mode=ro，全程只读',
                        manifest=dict(file_count=manifest_before['file_count'],
                                      tree_sha256=manifest_before['tree_sha256'])),
            plan=plan,
            cursor=0,
            reads_total=0,
            scan_batches=[],
            source_reads=[],
            version_events=[],
            match=None,
            adoption=None,
            invalidated_adoptions=[],
            stuck_slots=[],
            record=None,
        )
        state['stuck_slots'] = self._stuck_slots(state, snapshot)
        self.store.save_session(state)
        return self.public_state(state)

    # ------------------------------------------------------------------ 额度扫描
    def scan(self, session_id, budget, stop_on_match=True):
        budget = integer(budget, 1, MAX_SCAN_BUDGET, '候选读取额度')
        if type(stop_on_match) is not bool:
            raise invalid('stop_on_match 须为布尔值')
        with self._lock:
            state = self.store.load_session(check_session_id(session_id))
            if state['status'] == COMPLETED:
                raise conflict('borrow_session_completed', '会话已封存采用记录，不能继续扫描')
            snapshot, stripe_record, members, observed, _ = self._read_target(
                state['target']['stripe'])
            rejudgement = self._rejudge_against_target(
                state, snapshot, stripe_record, members, observed)

            source = SourceMedium(state['source']['root'], label=state['source'].get('label'))
            block_bytes = self.catalog.geometry.block_bytes
            batch = dict(seq=len(state['scan_batches']) + 1, requested_budget=budget,
                         at=now_iso(), reads=0, evaluated=[], stop=None,
                         version_rejudgement=rejudgement if rejudgement['version_changed'] else None)
            while state['cursor'] < len(state['plan']) and batch['reads'] < budget:
                candidate = state['plan'][state['cursor']]
                state['cursor'] += 1
                read_state, payload = source.read_candidate(candidate, block_bytes)
                batch['reads'] += 1
                state['reads_total'] += 1
                read_record = dict(ordinal=candidate['ordinal'],
                                   path=candidate['source'].get('path'),
                                   result=read_state, at=now_iso())
                if payload is not None:
                    read_record['sha256'] = digest(payload)
                state['source_reads'].append(read_record)
                if read_state != 'valid':
                    judgement = dict(target_token=snapshot['token'],
                                     target_revision=snapshot['revision'],
                                     verdict=f'read_{read_state}', slot=None,
                                     digest=None)
                    candidate['judgements'].append(judgement)
                    candidate['latest_verdict'] = judgement['verdict']
                    batch['evaluated'].append(dict(ordinal=candidate['ordinal'],
                                                   verdict=judgement['verdict'],
                                                   source_lba=candidate.get('source', {}).get('lba'),
                                                   same_address=candidate['same_address']))
                    continue
                candidate_digest = digest(payload)
                candidate['latest_digest'] = candidate_digest
                judgement = classify_candidate(candidate_digest, candidate, snapshot)
                candidate['judgements'].append(judgement)
                candidate['latest_verdict'] = judgement['verdict']
                batch['evaluated'].append(dict(
                    ordinal=candidate['ordinal'], verdict=judgement['verdict'],
                    slot=judgement['slot'], source_lba=candidate['source'].get('lba'),
                    same_address=candidate['same_address'],
                    generation=candidate.get('generation'),
                    sha256=candidate_digest))
                if judgement['verdict'] == 'match' and stop_on_match:
                    state['match'] = dict(ordinal=candidate['ordinal'], slot=judgement['slot'],
                                          digest=candidate_digest, target_token=snapshot['token'],
                                          at=now_iso())
                    state['status'] = MATCH_FOUND
                    batch['stop'] = 'match'
                    break

            if state['status'] not in (MATCH_FOUND, BORROWED_VERIFIED, BORROWED_UNVERIFIED,
                                       EVIDENCE_INVALIDATED, COMPLETED):
                if state['cursor'] >= len(state['plan']):
                    state['status'] = SEARCH_EXHAUSTED
                    batch['stop'] = batch['stop'] or 'plan_exhausted'
                else:
                    state['status'] = PAUSED_QUOTA
                    batch['stop'] = batch['stop'] or 'quota_spent'
            batch['cursor_after'] = state['cursor']
            state['scan_batches'].append(batch)
            state['updated_at'] = now_iso()
            state['stuck_slots'] = self._stuck_slots(state, snapshot)
            self.store.save_session(state)
            return self.public_state(state, last_batch=batch, rejudgement=rejudgement)

    def rejudge(self, session_id):
        with self._lock:
            state = self.store.load_session(check_session_id(session_id))
            snapshot, stripe_record, members, observed, _ = self._read_target(
                state['target']['stripe'])
            rejudgement = self._rejudge_against_target(
                state, snapshot, stripe_record, members, observed)
            state['updated_at'] = now_iso()
            self.store.save_session(state)
            return dict(session_id=state['session_id'], status=state['status'],
                        rejudgement=rejudgement, stuck_slots=state['stuck_slots'],
                        state=self.public_state(state))

    # ------------------------------------------------------------------ 借片与验证
    def adopt(self, session_id, ordinal):
        ordinal = integer(ordinal, 0, 100000, '候选序号')
        with self._lock:
            state = self.store.load_session(check_session_id(session_id))
            snapshot, stripe_record, members, observed, _ = self._read_target(
                state['target']['stripe'])
            self._rejudge_against_target(state, snapshot, stripe_record, members, observed)
            if ordinal >= len(state['plan']):
                raise invalid('候选序号超出本次候选队列')
            candidate = state['plan'][ordinal]
            latest = candidate.get('latest_verdict')
            if latest != 'match' or candidate.get('latest_digest') is None:
                raise conflict('borrow_candidate_not_matching',
                                '该候选在目标当前版本下不匹配任何缺失槽摘要，不能借片',
                                ordinal=ordinal, latest_verdict=latest,
                                target_token=snapshot['token'])
            slot = next((s for s in snapshot['missing']
                         if candidate['latest_digest'] == snapshot['digests'][s]), None)
            if slot is None:
                raise conflict('borrow_candidate_not_matching',
                               '候选指纹与目标当前缺失槽摘要不一致', ordinal=ordinal)

            source = SourceMedium(state['source']['root'], label=state['source'].get('label'))
            block_bytes = self.catalog.geometry.block_bytes
            read_state, payload = source.read_candidate(candidate, block_bytes)
            if read_state != 'valid':
                raise conflict('borrow_candidate_unreadable', '借片时源候选读取失败',
                               ordinal=ordinal, state=read_state)
            borrowed_digest = digest(payload)
            if borrowed_digest != candidate['latest_digest'] or \
                    borrowed_digest != snapshot['digests'][slot]:
                raise conflict('borrow_evidence_changed',
                               '源候选字节与扫描时指纹或目标摘要不一致，已中止借片',
                               ordinal=ordinal)

            evidence_path = self.store.evidence_file(session_id, ordinal, candidate['source']['token'])
            publish_file(evidence_path, payload)

            remaining = [s for s in snapshot['missing'] if s != slot]
            verifications = []
            if len(remaining) == 1:
                other = remaining[0]
                parts = []
                for member in members:
                    if member.slot == slot:
                        parts.append(payload)
                    elif member.slot == other:
                        continue
                    else:
                        observation = self.media.inspect(member, stripe_record)
                        if not observation.good:
                            raise conflict('borrow_survivor_unreadable',
                                           '校验推导所需的幸存片段不可读',
                                           slot=member.slot, state=observation.state)
                        parts.append(observation.payload)
                predicted = combine(parts, block_bytes)
                matched = digest(predicted) == snapshot['digests'][other]
                verifications.append(dict(
                    slot=other, method='xor_all_other_fragments',
                    predicted_sha256=digest(predicted), predicted_hex=predicted.hex(),
                    catalog_digest=snapshot['digests'][other], match=matched,
                    recoverable=matched,
                    basis=dict(borrowed_slot=slot,
                               survivor_slots=[m.slot for m in members
                                               if m.slot not in (slot, other)])))
            else:
                for other in remaining:
                    verifications.append(dict(
                        slot=other, method='xor_equation_underdetermined',
                        match=False, recoverable=False,
                        reason='仍有多个未知片段，单异或方程不能唯一确定'))

            # remaining 为空表示借片槽就是唯一缺片，摘要命中即完整恢复；
            # 多个未知时每项 match=False，all() 自然为假。
            all_verified = all(item.get('match') for item in verifications)
            adoption = dict(
                active=True, adopted_at=now_iso(),
                candidate_ordinal=ordinal,
                adopted_fragment=dict(
                    candidate_ordinal=ordinal,
                    origin=candidate['origin'],
                    medium=candidate['source']['medium'],
                    source_root=candidate['source']['root'],
                    member=candidate['source']['member'],
                    epoch=candidate['source']['epoch'],
                    stripe=candidate['source']['stripe'],
                    token=candidate['source']['token'],
                    source_role=candidate['source']['role'],
                    source_logical_address=candidate['source']['lba'],
                    source_path=candidate['source']['path'],
                    source_relative_path=candidate['source']['relative_path'],
                    source_generation=candidate.get('generation'),
                    length=len(payload),
                    sha256=borrowed_digest,
                    hex=payload.hex(),
                ),
                target=dict(stripe=snapshot['stripe'], address=state['address'],
                            token=snapshot['token'], revision=snapshot['revision'],
                            digests=list(snapshot['digests']), slot=slot,
                            expected_digest=snapshot['digests'][slot]),
                evidence_copy=dict(
                    absolute_path=str(evidence_path),
                    relative_path=str(evidence_path.relative_to(self.root)),
                    sha256=sha256_file(evidence_path)),
                remaining_verification=verifications,
                verified=all_verified,
            )
            state['adoption'] = adoption
            state['match'] = dict(ordinal=ordinal, slot=slot, digest=borrowed_digest,
                                  target_token=snapshot['token'], at=now_iso())
            state['status'] = BORROWED_VERIFIED if all_verified else BORROWED_UNVERIFIED
            state['updated_at'] = now_iso()
            state['stuck_slots'] = self._stuck_slots(state, snapshot)
            self.store.save_session(state)
            return self.public_state(state)

    # ------------------------------------------------------------------ 写回与封存
    def apply(self, session_id):
        with self._lock:
            state = self.store.load_session(check_session_id(session_id))
            snapshot, stripe_record, members, observed, _ = self._read_target(
                state['target']['stripe'])
            self._rejudge_against_target(state, snapshot, stripe_record, members, observed)
            adoption = state.get('adoption')
            if not adoption or not adoption.get('active'):
                raise conflict('borrow_evidence_stale',
                               '借片证据不存在或已按新目标版本失效，须重新扫描与借片',
                               session_status=state.get('status'))
            if state['status'] != BORROWED_VERIFIED or not adoption.get('verified'):
                raise conflict('borrow_not_verified',
                               '其余缺片尚未通过异或方程与目录摘要验证，不能投用借片',
                               remaining=adoption.get('remaining_verification'))
            if adoption['target']['token'] != snapshot['token']:
                raise conflict('borrow_version_changed',
                               '目标条带已发布新版本，借片证据须重新判断后再投用')

            borrowed = Path(adoption['evidence_copy']['absolute_path']).read_bytes()
            if digest(borrowed) != adoption['adopted_fragment']['sha256']:
                raise conflict('borrow_evidence_tampered', '证据副本摘要与采用记录不符')
            record_id = new_record_id()
            writes = []
            with self.catalog.transaction(write=True) as view:
                stripe_record = view.stripe(state['target']['stripe'])
                members = view.members()
                if stripe_record is None or stripe_record.token != adoption['target']['token']:
                    raise conflict('borrow_version_changed',
                                   '提交时目标条带版本已变化，借片证据须重新判断')
                borrowed_slot = adoption['target']['slot']
                self.media.store(members[borrowed_slot], stripe_record, borrowed)
                writes.append(dict(slot=borrowed_slot,
                                   path=str(self.media.path(members[borrowed_slot], stripe_record)),
                                   bytes_sha256=digest(borrowed), kind='borrowed_source_fragment'))
                for item in adoption['remaining_verification']:
                    if not item.get('match'):
                        continue
                    recovered = bytes.fromhex(item['predicted_hex'])
                    self.media.store(members[item['slot']], stripe_record, recovered)
                    writes.append(dict(slot=item['slot'],
                                       path=str(self.media.path(members[item['slot']], stripe_record)),
                                       bytes_sha256=digest(recovered),
                                       kind='xor_recovered_fragment'))
                view.advance()
                receipt = append(view, 'borrow_adopt', dict(
                    session=state['session_id'], stripe=state['target']['stripe'],
                    address=state['address'], borrowed_slot=borrowed_slot,
                    recovered_slots=[item['slot'] for item in adoption['remaining_verification']
                                     if item.get('match')],
                    source=dict(root=adoption['adopted_fragment']['source_root'],
                                 medium=adoption['adopted_fragment']['medium'],
                                 member=adoption['adopted_fragment']['member'],
                                 stripe=adoption['adopted_fragment']['stripe'],
                                 token=adoption['adopted_fragment']['token'],
                                 path=adoption['adopted_fragment']['source_path']),
                    candidate_ordinal=adoption['candidate_ordinal'],
                    record_id=record_id))
                new_revision = view.revision()

            with self.catalog.transaction() as view:
                probe_stripe = view.stripe(state['target']['stripe'])
                probe_members = view.members()
            probe = inspect_stripe(self.catalog.geometry, self.media, probe_members,
                                    state['target']['stripe'], probe_stripe)

            source = SourceMedium(state['source']['root'], label=state['source'].get('label'))
            manifest_after = source.manifest()
            manifest_before_tree = state['source'].get('manifest', {}).get('tree_sha256')
            manifest_unchanged = manifest_before_tree == manifest_after['tree_sha256']

            record = self._build_record(state, adoption, writes, receipt, new_revision,
                                        probe, manifest_after, manifest_unchanged, record_id)
            record_path, latest_path = self.store.save_record(record)
            state['record'] = dict(id=record['record_id'], path=str(record_path),
                                   latest_path=str(latest_path))
            state['status'] = COMPLETED
            state['applied'] = dict(at=now_iso(), receipt_seq=receipt['seq'],
                                    revision=new_revision, writes=writes,
                                    probe_state=probe['state'], probe_invalid=probe['invalid'],
                                    source_manifest_unchanged=manifest_unchanged)
            state['updated_at'] = now_iso()
            self.store.save_session(state)
            return record

    def _build_record(self, state, adoption, writes, receipt, revision, probe,
                      manifest_after, manifest_unchanged, record_id):
        af = adoption['adopted_fragment']
        return dict(
            record_schema=RECORD_SCHEMA,
            record_id=record_id,
            sealed_at=now_iso(),
            session_id=state['session_id'],
            workflow='borrow-fragment-recovery',
            target=dict(
                root=state['target']['root'],
                geometry=state['target']['geometry'],
                stripe=state['target']['stripe'],
                logical_address=state['address'],
                version_token=adoption['target']['token'],
                revision_at_adoption=adoption['target']['revision'],
                revision_after_apply=revision,
                digests=adoption['target']['digests'],
                missing_slots_at_attach=state['target'].get('missing'),
                adopted_slot=adoption['target']['slot'],
                recovered_slots=[item['slot'] for item in adoption['remaining_verification']
                                 if item.get('match')]),
            source=dict(
                medium_label=state['source']['label'],
                root=state['source']['root'],
                catalog=state['source']['catalog'],
                geometry=state['source']['geometry'],
                access_mode='目录库只读 URI（immutable=1 / mode=ro）；片段 O_RDONLY；工作流无源根写路径',
                readonly_attestation=dict(
                    manifest_before_tree=state['source'].get('manifest', {}).get('tree_sha256'),
                    manifest_after_tree=manifest_after['tree_sha256'],
                    manifest_unchanged=manifest_unchanged,
                    file_count=manifest_after['file_count'],
                    manifest=manifest_after)),
            adopted_fragment=dict(
                candidate_ordinal=af['candidate_ordinal'],
                origin=af['origin'],
                which_medium=dict(label=af['medium'], root=af['source_root'],
                                  catalog=state['source']['catalog']),
                which_fragment=dict(member=af['member'], epoch=af['epoch'],
                                    stripe=af['stripe'], token=af['token'],
                                    source_role=af['source_role'],
                                    source_logical_address=af['source_logical_address'],
                                    path=af['source_path'],
                                    relative_path=af['source_relative_path'],
                                    generation=af['source_generation']),
                length=af['length'],
                sha256=af['sha256'],
                evidence_copy=adoption['evidence_copy']),
            matching=dict(target_slot=adoption['target']['slot'],
                          judged_against_token=adoption['target']['token'],
                          target_digest=adoption['target']['expected_digest'],
                          adopted_digest=af['sha256'], match=True),
            remaining_verification=adoption['remaining_verification'],
            apply=dict(applied=True, receipt_seq=receipt['seq'], receipt_kind=receipt['kind'],
                       writes=writes, post_probe=dict(state=probe['state'],
                                                      invalid=probe['invalid'],
                                                      version=probe.get('version'))),
            scan_trace=[dict(ordinal=item['ordinal'],
                             verdict=item['latest_verdict'],
                             latest_judgement=item['judgements'][-1] if item['judgements'] else None,
                             same_address=item['same_address'],
                             source=dict(member=item['source']['member'],
                                         stripe=item['source']['stripe'],
                                         token=item['source']['token'],
                                         lba=item['source']['lba'],
                                         path=item['source']['path']))
                        for item in state['plan'] if item['judgements']],
            version_events=state.get('version_events', []),
            verification_recipe=(
                'python3 -m examples.borrow_demo --verify-record <本记录路径>；'
                '复核器会重算证据副本与源片段指纹、对照目标目录摘要、'
                '并重跑异或方程确认全部槽位。'),
        )

    # ------------------------------------------------------------------ 读取视图
    def public_state(self, state, last_batch=None, rejudgement=None):
        view = dict(state)
        if last_batch is not None:
            view['last_batch'] = last_batch
        if rejudgement is not None:
            view['last_rejudgement'] = rejudgement
        return view

    def state(self, session_id):
        return self.store.load_session(check_session_id(session_id))

    def sessions(self):
        return self.store.list_sessions()

    def record(self, session_id=None):
        return self.store.load_record(session_id)


def asdict_geometry(geometry):
    return dict(members=geometry.members, stripes=geometry.stripes,
                block_bytes=geometry.block_bytes, width=geometry.width)


# ---------------------------------------------------------------------------
# 记录独立复核
# ---------------------------------------------------------------------------

def verify_sealed_record(record):
    """按封存记录重新取证；返回逐项检查结果。不依赖会话内存状态。"""
    checks = []

    def add(name, ok, detail=None):
        checks.append(dict(name=name, ok=bool(ok), detail=detail))

    target = record.get('target', {})
    adopted = record.get('adopted_fragment', {})
    evidence = adopted.get('evidence_copy', {})
    source_info = record.get('source', {})

    evidence_path = Path(evidence.get('absolute_path', ''))
    add('evidence_copy_exists', evidence_path.is_file(), str(evidence_path))
    if evidence_path.is_file():
        add('evidence_copy_sha256', sha256_file(evidence_path) == adopted.get('sha256'),
            dict(expected=adopted.get('sha256'), actual=sha256_file(evidence_path)))

    source_path = Path(adopted.get('which_fragment', {}).get('path', ''))
    if source_path.is_file():
        add('source_fragment_present', True, str(source_path))
        add('source_fragment_sha256', sha256_file(source_path) == adopted.get('sha256'),
            dict(expected=adopted.get('sha256'), actual=sha256_file(source_path)))
        frag = adopted['which_fragment']
        expected_name = f"{frag['stripe']:05d}-{frag['token']}.blk"
        add('source_coordinates_match_path', source_path.name == expected_name and
            source_path.parent.parent.name == f"member-{frag['member']:02}",
            source_path.relative_to(Path(source_info.get('root', '/'))).as_posix())
    else:
        add('source_fragment_present', False, f'源介质当前不可达：{source_path}（证据副本仍可复核）')

    target_root = Path(target.get('root', ''))
    catalog_path = target_root / 'loom.sqlite3'
    if catalog_path.is_file():
        from .catalog import Catalog
        catalog = Catalog(catalog_path)
        media = Media(target_root / 'member-media', catalog.geometry.block_bytes)
        with catalog.transaction() as view:
            stripe = view.stripe(target['stripe'])
            members = view.members()
        add('target_stripe_version', stripe is not None and stripe.token == target.get('version_token'),
            dict(record_token=target.get('version_token'), current_token=stripe.token if stripe else None))
        if stripe is not None:
            slot = target.get('adopted_slot')
            add('adopted_slot_digest', stripe.digests[slot] == adopted.get('sha256'),
                dict(slot=slot, catalog_digest=stripe.digests[slot],
                     evidence_digest=adopted.get('sha256')))
            observations = [media.inspect(member, stripe) for member in members]
            add('target_all_fragments_valid', all(item.good for item in observations),
                dict(states=[item.state for item in observations]))
            if all(item.good for item in observations):
                parity = combine((item.payload for item in observations),
                                 catalog.geometry.block_bytes)
                add('target_xor_equation_sound', not any(parity),
                    dict(residual_sha256=digest(parity)))
                for item in record.get('remaining_verification', []):
                    other = item['slot']
                    parts = [observations[s].payload for s in range(len(observations)) if s != other]
                    predicted = combine(parts, catalog.geometry.block_bytes)
                    add(f'recovered_slot_{other}_digest',
                        digest(predicted) == stripe.digests[other] == item.get('catalog_digest'),
                        dict(slot=other, predicted_sha256=digest(predicted),
                             catalog_digest=stripe.digests[other]))
    else:
        add('target_catalog_present', False, str(catalog_path))

    attestation = source_info.get('readonly_attestation', {})
    add('source_manifest_unchanged', attestation.get('manifest_unchanged') is True,
        dict(before=attestation.get('manifest_before_tree'),
             after=attestation.get('manifest_after_tree')))

    # 源介质当前不可达（source_fragment_present=False）不算复核失败：
    # 目标根内的证据副本、目标目录摘要与异或方程已足以复核采用记录。
    blocking = [check for check in checks
                if not check['ok'] and check['name'] != 'source_fragment_present']
    return dict(verified=not blocking, record_id=record.get('record_id'),
                session_id=record.get('session_id'), checks=checks,
                failures=[check['name'] for check in blocking])


def verify_record_file(path):
    path = Path(path)
    record = json.loads(path.read_text(encoding='utf-8'))
    return verify_sealed_record(record)
