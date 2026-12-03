from .errors import conflict
from .journal import append
from .records import Member


def isolate(view, slot):
    current = view.members()[slot]
    if current.state != 'online':
        raise conflict('member_state', '仅在线成员可隔离')
    return transition(view, current, 'offline', 'offline')


def reattach(view, media, slot):
    current = view.members()[slot]
    if current.state != 'offline':
        raise conflict('member_state', '仅已隔离的原成员可复验归位')
    for stripe in view.stripes():
        observed = media.inspect(current, stripe, physical=True)
        if not observed.good:
            raise conflict('reattach_incomplete', '原介质缺少有效的当前片段', stripe=stripe.index,
                           state=observed.state)
    return transition(view, current, 'online', 'reattach')


def transition(view, member, state, kind, *, epoch=None):
    selected_epoch = member.epoch if epoch is None else epoch
    view.set_member(Member(member.slot, selected_epoch, state))
    view.advance()
    return append(view, kind, dict(member=member.slot, epoch=selected_epoch, previous=member.state, state=state))
