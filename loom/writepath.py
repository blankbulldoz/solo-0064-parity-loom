from uuid import uuid4

from . import faultgate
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
    receipt = None
    with catalog.transaction(write=True) as view:
        view.guard(expected)
        members = view.members()
        online = [member for member in members if member.state == 'online']
        if len(online) < geometry.width:
            raise conflict('write_unavailable', '在线成员数不足，无法提交写入')
        revision = view.advance()
        versions = {}
        for order, (index, positions) in enumerate(grouping.items()):
            layout = locate(geometry, index)
            fragments = assemble(geometry, media, members, view.stripe(index), layout,
                                 {offset: blocks[lba - start] for lba, offset in positions.items()})
            stripe = Stripe(index, uuid4().hex, revision,
                            tuple(digest(fragments[slot]) for slot in range(geometry.members)))
            for member in online:
                media.store(member, stripe, fragments[member.slot])
            view.publish(stripe)
            versions[str(index)] = stripe.token
            # 检查点一：本笔首条带的新代片段已经逐个原子落盘，但目录事务尚未提交。
            if order == 0:
                faultgate.crash(faultgate.PRE_COMMIT, revision=revision, start=start,
                                count=len(blocks), persisted_stripe=index,
                                pending_stripes=list(grouping)[1:], versions=versions)
        receipt = append(view, 'write', dict(start=start, count=len(blocks), versions=versions,
                                             omitted=[member.slot for member in members if member.state != 'online']))
    # 检查点二：目录事务（含新指针与回执）已提交，但 HTTP 成功回执尚未发出。
    faultgate.crash(faultgate.POST_COMMIT, revision=receipt['revision'], seq=receipt['seq'],
                    start=start, count=len(blocks), versions=receipt['detail']['versions'])
    return receipt
