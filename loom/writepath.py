from uuid import uuid4

from .codec import digest, encode
from .decode import Decoder
from .errors import conflict, invalid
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


def write_blocks(catalog, media, start, blocks, expected=None, conditions=None):
    geometry = catalog.geometry
    addresses = geometry.span(start, len(blocks))
    grouping = groups(geometry, addresses)
    with catalog.transaction(write=True) as view:
        view.guard(expected)
        if conditions is not None:
            guard_blocks(view, addresses, conditions)
        members = view.members()
        online = [member for member in members if member.state == 'online']
        if len(online) < geometry.width:
            raise conflict('write_unavailable', '在线成员数不足，无法提交写入')
        revision = view.advance()
        versions = {}
        block_tokens = {}
        for index, positions in grouping.items():
            layout = locate(geometry, index)
            fragments = assemble(geometry, media, members, view.stripe(index), layout,
                                 {offset: blocks[lba - start] for lba, offset in positions.items()})
            stripe = Stripe(index, uuid4().hex, revision,
                            tuple(digest(fragments[slot]) for slot in range(geometry.members)))
            for member in online:
                media.store(member, stripe, fragments[member.slot])
            view.publish(stripe)
            versions[str(index)] = stripe.token
            for lba in positions:
                block_tokens[lba] = uuid4().hex
        if conditions is not None:
            view.publish_conditions(block_tokens)
        detail = dict(start=start, count=len(blocks), versions=versions,
                      omitted=[member.slot for member in members if member.state != 'online'])
        if conditions is not None:
            detail['conditions'] = {str(lba): token for lba, token in block_tokens.items()}
        return append(view, 'write', detail)


def guard_blocks(view, addresses, conditions):
    current = view.block_conditions(addresses)
    conflicts = []
    for lba in addresses:
        if lba not in conditions:
            raise invalid(f'条件提交缺少逻辑块 {lba} 的条件')
        if conditions[lba] != current[lba]:
            conflicts.append(dict(lba=lba, expected=conditions[lba], current=current[lba]))
    if conflicts:
        raise conflict('block_conflict', '目标块条件已变化，请重读相关地址', conflicts=conflicts)
