from .decode import Decoder
from .errors import conflict
from .journal import append


def restore(view, media, index, slot):
    stripe = view.stripe(index)
    members = view.members()
    member = members[slot]
    if stripe is None or member.state != 'online':
        raise conflict('repair_not_applicable', '只可修复已发布条带的在线成员片段')
    decoder = Decoder(media, members, stripe)
    previous = decoder.observation(slot)
    if previous.good:
        return dict(changed=False, stripe=index, member=slot, revision=view.revision())
    media.store(member, stripe, decoder.reconstruct(slot))
    view.advance()
    return append(view, 'repair', dict(changed=True, stripe=index, member=slot, version=stripe.token,
                                       previous=previous.state))
