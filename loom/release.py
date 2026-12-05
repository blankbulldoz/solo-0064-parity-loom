from uuid import uuid4

from .codec import digest, encode
from .decode import Decoder
from .errors import LoomError, conflict
from .journal import append
from .layout import groups, locate
from .records import Stripe


def compose(geometry, media, members, stripe, index, released):
    """Compose a stripe where only the released lanes become implicit zero.

    Surviving lanes are read from the current generation; released lanes are
    not read at all. An edge stripe therefore needs its surviving bytes to be
    trustworthy, while a fully released stripe never touches its old
    fragments.
    """
    layout = locate(geometry, index)
    decoder = Decoder(media, members, stripe)
    data = []
    for lane in range(geometry.width):
        if lane in released:
            data.append(bytes(geometry.block_bytes))
        else:
            data.append(decoder.read(layout.data[lane])[0])
    return encode(layout, data, geometry.block_bytes)


def plan_stripe(geometry, media, members, view, index, released):
    current = view.stripe(index)
    if current is None:
        return dict(index=index, released=released, mode='empty', current=None)
    if released == frozenset(range(geometry.width)):
        return dict(index=index, released=released, mode='implicit', current=current)
    try:
        fragments = compose(geometry, media, members, current, index, released)
    except LoomError as error:
        raise conflict('release_incomplete', '边缘条带仍有必须保留的块无法恢复',
                       stripe=index, released=sorted(released),
                       cause=dict(code=error.code, **error.details)) from error
    return dict(index=index, released=released, mode='rewritten', current=current,
                fragments=fragments, token=uuid4().hex)


def release_blocks(catalog, media, start, count, expected=None):
    geometry = catalog.geometry
    grouping = groups(geometry, geometry.span(start, count))
    with catalog.transaction(write=True) as view:
        view.guard(expected)
        members = view.members()
        online = [member for member in members if member.state == 'online']
        if len(online) < geometry.width:
            raise conflict('release_unavailable', '在线成员数不足，无法提交释放')
        # Planning reads every surviving edge lane before anything is
        # published. A refusal therefore leaves the catalog untouched.
        plans = [plan_stripe(geometry, media, members, view, index, frozenset(positions.values()))
                 for index, positions in grouping.items()]
        changed = any(plan['mode'] != 'empty' for plan in plans)
        revision = view.advance() if changed else view.revision()
        entries = []
        discards = []
        stored = []
        try:
            for plan in plans:
                index = plan['index']
                current = plan['current']
                entry = dict(stripe=index, released=sorted(plan['released']), mode=plan['mode'], version=None)
                if current is not None:
                    entry['previous'] = current.token
                if plan['mode'] == 'implicit':
                    view.withdraw(index)
                    discards.extend((member, current) for member in members)
                elif plan['mode'] == 'rewritten':
                    stripe = Stripe(index, plan['token'], revision,
                                    tuple(digest(plan['fragments'][slot]) for slot in range(geometry.members)))
                    for member in online:
                        media.store(member, stripe, plan['fragments'][member.slot])
                        stored.append((member, stripe))
                    view.publish(stripe)
                    entry['version'] = stripe.token
                    discards.extend((member, current) for member in members)
                entries.append(entry)
            detail = dict(release=uuid4().hex, start=start, count=count, changed=changed,
                          status='applied' if changed else 'empty', stripes=entries)
            receipt = append(view, 'release', detail)
        except BaseException:
            for member, stripe in stored:
                media.discard(member, stripe)
            raise
    # Old generations are unlinked only after the catalog commit. A stop
    # between the two steps leaves unreferenced history at most, never a
    # current pointer without bytes.
    for member, stripe in discards:
        media.discard(member, stripe)
    return receipt
