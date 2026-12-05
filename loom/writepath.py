from uuid import uuid4

from .codec import digest, encode
from .decode import Decoder
from .errors import conflict
from .journal import append
from .layout import groups, locate
from .records import Stripe


def assemble(geometry, media, members, current, layout, replacements):
    decoder = Decoder(media, members, current) if current else None
    data = []
    for offset, slot in enumerate(layout.data):
        if offset in replacements:
            payload = replacements[offset]
        elif decoder:
            payload, _ = decoder.read(slot)
        else:
            payload = bytes(geometry.block_bytes)
        data.append(payload)
    return encode(layout, data, geometry.block_bytes)


def write_blocks(catalog, media, start, blocks, expected=None):
    geometry = catalog.geometry
    grouping = groups(geometry, geometry.span(start, len(blocks)))
    with catalog.transaction(write=True) as view:
        view.guard(expected)
        members = view.members()
        online = [member for member in members if member.state == 'online']
        if len(online) < geometry.width:
            raise conflict('write_unavailable', '在线成员数不足，无法提交写入')
        handoff = view.handoff_job()
        revision = view.advance()
        versions = {}
        for index, positions in grouping.items():
            layout = locate(geometry, index)
            fragments = assemble(geometry, media, members, view.stripe(index), layout,
                                 {offset: blocks[lba - start] for lba, offset in positions.items()})
            stripe = Stripe(index, uuid4().hex, revision,
                            tuple(digest(fragments[slot]) for slot in range(geometry.members)))
            for member in online:
                media.store(member, stripe, fragments[member.slot])
            view.publish(stripe)
            if handoff is not None and handoff['state'] == 'copying':
                view.mark_handoff_dirty(positions.keys())
            versions[str(index)] = stripe.token
        return append(view, 'write', dict(start=start, count=len(blocks), versions=versions,
                                          omitted=[member.slot for member in members if member.state != 'online']))
