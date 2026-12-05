from .decode import Decoder
from .errors import LoomError, conflict
from .journal import append
from .topology import transition


def begin(view, slot):
    members = view.members()
    target = members[slot]
    if view.handoff_job() is not None:
        raise conflict('handoff_in_progress', '整阵列交接进行中，不能同时开始单盘替换')
    if target.state != 'offline' or any(m.state == 'rebuilding' for m in members):
        raise conflict('replacement_not_applicable', '换盘需要一个已隔离成员，且一次只允许一个替换代次')
    return transition(view, target, 'rebuilding', 'begin', epoch=target.epoch + 1)


def replacement(view):
    members = view.members()
    target = next((member for member in members if member.state == 'rebuilding'), None)
    if target is None:
        raise conflict('no_replacement', '当前没有待重建成员')
    return members, target


def pending(view, media, target):
    return [stripe for stripe in view.stripes() if not media.inspect(target, stripe, physical=True).good]


def progress(view, media):
    _, target = replacement(view)
    outstanding = pending(view, media, target)
    total = len(view.stripes())
    return dict(member=target.slot, epoch=target.epoch, remaining=[stripe.index for stripe in outstanding],
                done=total - len(outstanding), written=total, revision=view.revision())


def step(view, media, budget):
    members, target = replacement(view)
    repaired = []
    blocked = None
    for stripe in pending(view, media, target)[:budget]:
        try:
            rebuilt = Decoder(media, members, stripe).reconstruct(target.slot)
        except LoomError as error:
            blocked = dict(code=error.code, **error.details)
            break
        media.store(target, stripe, rebuilt)
        repaired.append(stripe.index)
    if repaired:
        view.advance()
    return append(view, 'step', dict(member=target.slot, epoch=target.epoch, completed=repaired,
                                     blocked=blocked, remaining=progress(view, media)['remaining']))


def activate(view, media):
    members, target = replacement(view)
    if any(member.slot != target.slot and member.state != 'online' for member in members):
        raise conflict('partner_offline', '仍有伙伴成员未在线')
    for stripe in view.stripes():
        for member in members:
            observed = media.inspect(member, stripe, physical=member == target)
            if not observed.good:
                raise conflict('activation_incomplete', '当前版本尚未达到可投用条件', stripe=stripe.index,
                               member=member.slot, state=observed.state)
    return transition(view, target, 'online', 'activate')
