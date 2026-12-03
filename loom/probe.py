from .codec import combine
from .decode import Decoder
from .errors import LoomError
from .layout import locate


def inspect_stripe(geometry, media, members, index, stripe):
    layout = locate(geometry, index)
    roles = layout.roles()
    if stripe is None:
        for role in roles:
            role['health'] = 'implicit'
        return dict(stripe=index, version=None, state='implicit', fragments=roles, invalid=[])

    decoder = Decoder(media, members, stripe)
    observed = [decoder.observation(member.slot) for member in members]
    invalid = [slot for slot, item in enumerate(observed) if not item.good]
    for role, item, fingerprint in zip(roles, observed, stripe.digests, strict=True):
        role.update(health=item.state, digest=fingerprint)
    if invalid:
        state = 'unavailable'
        if len(invalid) == 1:
            try:
                decoder.reconstruct(invalid[0])
                state = 'recoverable'
            except LoomError:
                pass
    else:
        parity = combine((item.payload for item in observed), geometry.block_bytes)
        state = 'equation_mismatch' if any(parity) else 'sound'
    return dict(stripe=index, version=stripe.token, written_revision=stripe.revision,
                state=state, fragments=roles, invalid=invalid)
