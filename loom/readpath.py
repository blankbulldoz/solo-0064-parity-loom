from .decode import Decoder
from .layout import groups, locate


def read_blocks(catalog, media, start, count):
    geometry = catalog.geometry
    grouping = groups(geometry, geometry.span(start, count))
    blocks = []
    with catalog.transaction() as view:
        revision = view.revision()
        members = view.members()
        conditions = view.block_conditions(geometry.span(start, count))
        for index, positions in grouping.items():
            stripe = view.stripe(index)
            layout = locate(geometry, index)
            decoder = Decoder(media, members, stripe) if stripe else None
            for lba, offset in positions.items():
                payload, source = decoder.read(layout.data[offset]) if decoder else (bytes(geometry.block_bytes), 'implicit')
                blocks.append(dict(lba=lba, stripe=index, member=layout.data[offset], source=source,
                                   hex=payload.hex(), version=stripe.token if stripe else None,
                                   condition=conditions[lba]))
    return dict(revision=revision, blocks=blocks)
