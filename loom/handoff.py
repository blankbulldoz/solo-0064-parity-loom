from math import ceil
from uuid import uuid4

from .codec import digest, encode
from .decode import Decoder
from .errors import LoomError, conflict, invalid
from .geometry import Geometry, integer
from .journal import append
from .layout import groups, locate
from .records import Stripe


def target_geometry(source, target_members):
    integer(target_members, 3, 6, '目标成员数')
    if target_members == source.members:
        raise invalid('目标成员数必须与源阵列不同')
    target_width = target_members - 1
    target_stripes = ceil(source.blocks / target_width)
    geometry = Geometry(target_members, target_stripes, source.block_bytes)
    if geometry.blocks < source.blocks or geometry.block_bytes != source.block_bytes:
        raise conflict('handoff_capacity', '目标几何无法覆盖源逻辑容量')
    return geometry


def require_job(view):
    job = view.handoff_job()
    if job is None:
        raise conflict('no_handoff', '当前没有进行中的阵列交接')
    return job


def job_geometry(job):
    return Geometry(job['target_members'], job['target_stripes'], job['block_bytes'])


def begin(view, source_geometry, target_members):
    if view.handoff_job() is not None:
        raise conflict('handoff_exists', '已有进行中的阵列交接')
    if any(member.state == 'rebuilding' for member in view.members()):
        raise conflict('rebuild_in_progress', '单盘替换进行中，不能同时开始整阵列交接')
    if any(member.state != 'online' for member in view.members()):
        raise conflict('handoff_source_unhealthy', '交接开始前源阵列成员必须全部在线')
    geometry = target_geometry(source_geometry, target_members)
    view.create_handoff_job(geometry.members, geometry.stripes, geometry.block_bytes)
    view.ensure_handoff_lbas(range(source_geometry.blocks))
    view.advance()
    return append(view, 'handoff_begin', dict(target_members=geometry.members,
                                              target_stripes=geometry.stripes,
                                              block_bytes=geometry.block_bytes,
                                              logical_blocks=source_geometry.blocks))


def _work_set(view, source_geometry):
    pending = [lba for lba, (copied, dirty) in view.handoff_lbas().items() if not copied or dirty]
    return pending, groups(source_geometry, pending)


def progress(view):
    job = require_job(view)
    states = view.handoff_lbas()
    copied = sum(1 for copied_flag, _ in states.values() if copied_flag)
    dirty = sum(1 for _, dirty_flag in states.values() if dirty_flag)
    total = len(states)
    return dict(state=job['state'], target=dict(members=job['target_members'],
                                                 stripes=job['target_stripes'],
                                                 block_bytes=job['block_bytes']),
                blocks=dict(total=total, copied=copied, dirty=dirty,
                            uncopied=total - copied, outstanding=(total - copied) + dirty),
                blocked=job['blocked'], revision=view.revision())


def _progress_tail(view):
    snapshot = progress(view)
    return dict(blocks=snapshot['blocks'], blocked_lba=snapshot['blocked'])


def step(view, source_media, target_media, budget):
    integer(budget, 1, 128, '交接预算')
    job = require_job(view)
    if job['state'] != 'copying':
        raise conflict('handoff_finalized', '交接已完成切换')
    source_geometry = view.geometry_snapshot()
    target_geom = job_geometry(job)
    target_members = view.handoff_members()
    pending, pending_groups = _work_set(view, source_geometry)
    if not pending and job['blocked'] is None:
        return append(view, 'handoff_step', dict(budget=budget, spent=0, completed=[],
                                                 source_stripes=[], target_stripes=[],
                                                 blocked=None, **_progress_tail(view)))

    # 以 LBA 为额度单位，但按源条带整体取用，保证一笔复制读到同一源版本。
    chosen = []
    spent = 0
    for index in sorted(pending_groups):
        size = len(pending_groups[index])
        if spent + size > budget:
            break
        chosen.append(index)
        spent += size

    captured = {}
    blocked = None
    members = view.members()
    target_groups = {}
    for index in chosen:
        stripe = view.stripe(index)
        decoder = Decoder(source_media, members, stripe) if stripe else None
        layout = locate(source_geometry, index)
        for lba in sorted(pending_groups[index]):
            offset = lba % source_geometry.width
            try:
                if decoder is None:
                    payload = bytes(source_geometry.block_bytes)
                else:
                    payload, _ = decoder.read(layout.data[offset])
            except LoomError as error:
                blocked = dict(code=error.code, message=error.message, source_stripe=index,
                               lba=lba, target_stripe=lba // target_geom.width,
                               unavailable=error.details.get('unavailable', {}))
                break
            captured[lba] = payload
        if blocked is not None:
            break
        for lba in pending_groups[index]:
            target_groups.setdefault(lba // target_geom.width, set()).add(lba)

    if blocked is not None:
        view.set_handoff_blocked(blocked)
        view.advance()
        return append(view, 'handoff_step', dict(budget=budget, spent=0, completed=[],
                                                 source_stripes=[], target_stripes=[],
                                                 blocked=blocked, **_progress_tail(view)))

    if job['blocked'] is not None:
        view.set_handoff_blocked(None)

    touched_target = []
    for target_index in sorted(target_groups):
        layout = locate(target_geom, target_index)
        existing = view.handoff_stripe(target_index)
        data = []
        for offset, slot in enumerate(layout.data):
            lba = target_index * target_geom.width + offset
            if lba in captured:
                payload = captured[lba]
            elif existing is not None:
                payload = target_media.inspect(target_members[slot], existing, physical=True).payload
            else:
                payload = bytes(target_geom.block_bytes)
            data.append(payload)
        fragments = encode(layout, data, target_geom.block_bytes)
        stripe = Stripe(target_index, uuid4().hex, view.revision(),
                        tuple(digest(fragments[slot]) for slot in range(target_geom.members)))
        for member in target_members:
            target_media.store(member, stripe, fragments[member.slot])
        view.publish_handoff_stripe(stripe)
        touched_target.append(target_index)

    view.mark_handoff_copied(captured.keys())
    completed = sorted(captured)
    view.advance()
    return append(view, 'handoff_step', dict(budget=budget, spent=spent, completed=completed,
                                             source_stripes=sorted(set(lba // source_geometry.width
                                                                       for lba in completed)),
                                             target_stripes=touched_target, blocked=None,
                                             **_progress_tail(view)))


def cutover(view, target_media):
    job = require_job(view)
    if job['state'] != 'copying':
        raise conflict('handoff_finalized', '交接已完成切换')
    if job['blocked'] is not None:
        raise conflict('handoff_blocked', '仍有暂不可恢复的源数据，无法切换',
                      blocked=job['blocked'])
    states = view.handoff_lbas()
    outstanding = [lba for lba, (copied, dirty) in states.items() if not copied or dirty]
    if outstanding:
        raise conflict('handoff_incomplete', '目标尚未追平全部逻辑地址',
                      first=outstanding[0], remaining=len(outstanding))
    if any(member.state != 'online' for member in view.members()):
        raise conflict('handoff_source_unhealthy', '切换前源阵列成员必须全部在线')

    geometry = job_geometry(job)
    target_members = view.handoff_members()
    for stripe in view.handoff_stripes():
        for member in target_members:
            observed = target_media.inspect(member, stripe, physical=True)
            if not observed.good:
                raise conflict('cutover_incomplete', '目标阵列片段未达到投用条件',
                               stripe=stripe.index, member=member.slot, state=observed.state)
    before = view.revision()
    view.adopt_handoff_geometry(geometry)
    receipt = append(view, 'handoff_cutover', dict(source_revision=before,
                                                   members=geometry.members,
                                                   stripes=geometry.stripes,
                                                   block_bytes=geometry.block_bytes,
                                                   logical_blocks=len(states)))
    view.advance()
    return receipt
