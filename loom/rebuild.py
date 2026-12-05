import json

from .decode import Decoder
from .errors import LoomError, conflict
from .journal import append
from .topology import transition


# 急用范围连续优先的尝试上限。达到该值后若冷区仍有候选，
# 下一笔预算必须先给一条冷条带，使两类工作都可被观测推进。
URGENT_RUN = 2


def begin(view, slot):
    members = view.members()
    target = members[slot]
    if target.state != 'offline' or any(m.state == 'rebuilding' for m in members):
        raise conflict('replacement_not_applicable', '换盘需要一个已隔离成员，且一次只允许一个替换代次')
    receipt = transition(view, target, 'rebuilding', 'begin', epoch=target.epoch + 1)
    reset_plan(view, slot, target.epoch + 1)
    return receipt


def reset_plan(view, slot, epoch):
    view.db.execute('DELETE FROM rebuild_attempts WHERE member = ?', (slot,))
    view.db.execute('INSERT OR REPLACE INTO rebuild_plan '
                    '(member, epoch, urgent_first, urgent_count, rounds, since_cold) '
                    'VALUES (?, ?, NULL, NULL, 0, 0)', (slot, epoch))


def replacement(view):
    members = view.members()
    target = next((member for member in members if member.state == 'rebuilding'), None)
    if target is None:
        raise conflict('no_replacement', '当前没有待重建成员')
    return members, target


def pending(view, media, target):
    return [stripe for stripe in view.stripes() if not media.inspect(target, stripe, physical=True).good]


def plan(view, target):
    row = view.db.execute('SELECT member, epoch, urgent_first, urgent_count, rounds, since_cold '
                          'FROM rebuild_plan WHERE member = ?', (target.slot,)).fetchone()
    return row if row is not None and row['epoch'] == target.epoch else None


def ensure_plan(view, target):
    row = plan(view, target)
    if row is None:
        reset_plan(view, target.slot, target.epoch)
        row = plan(view, target)
    return row


def urgent_scope(geometry, row):
    """Return the reported urgent block and the set of stripes it covers."""
    first, count = (row['urgent_first'], row['urgent_count']) if row is not None else (None, None)
    if first is None:
        return None, set()
    return (dict(start=first, count=count),
            {lba // geometry.width for lba in range(first, first + count)})


def attempts(view, target):
    rows = view.db.execute('SELECT stripe, attempts, last_outcome, last_round, kind, detail '
                           'FROM rebuild_attempts WHERE member = ? AND epoch = ?',
                           (target.slot, target.epoch))
    return {row['stripe']: dict(stripe=row['stripe'], attempts=row['attempts'],
                                outcome=row['last_outcome'], round=row['last_round'],
                                kind=row['kind'],
                                reason=None if row['detail'] is None else json.loads(row['detail']))
            for row in rows}


def progress(view, geometry, media):
    _, target = replacement(view)
    outstanding = pending(view, media, target)
    plan_row = plan(view, target)
    block, in_scope = urgent_scope(geometry, plan_row)
    history = attempts(view, target)
    waiting = {stripe.index for stripe in outstanding}
    entries = []
    for index, entry in sorted(history.items()):
        if index not in waiting:
            state = 'valid'
        elif entry['outcome'] == 'completed':
            state = 'rework'
        else:
            state = 'blocked'
        entry['urgent'] = index in in_scope
        entries.append(dict(entry, current=state))
    is_urgent = lambda stripe: stripe.index in in_scope
    return dict(member=target.slot, epoch=target.epoch,
                remaining=[stripe.index for stripe in outstanding],
                done=len(view.stripes()) - len(outstanding), written=len(view.stripes()),
                valid=[stripe.index for stripe in view.stripes() if stripe.index not in waiting],
                attempted=entries,
                rework=[entry['stripe'] for entry in entries if entry['current'] == 'rework'],
                blocked=[entry['stripe'] for entry in entries if entry['current'] == 'blocked'],
                urgent=block,
                urgent_remaining=[stripe.index for stripe in outstanding if is_urgent(stripe)],
                cold_remaining=[stripe.index for stripe in outstanding if not is_urgent(stripe)],
                rounds=plan_row['rounds'] if plan_row else 0,
                since_cold=plan_row['since_cold'] if plan_row else 0,
                revision=view.revision())


def record(view, target, stripe, kind, outcome, round_number, *, detail=None):
    row = view.db.execute('SELECT attempts FROM rebuild_attempts '
                          'WHERE member = ? AND epoch = ? AND stripe = ?',
                          (target.slot, target.epoch, stripe)).fetchone()
    count = (row['attempts'] if row else 0) + 1
    view.db.execute('INSERT OR REPLACE INTO rebuild_attempts '
                    '(member, epoch, stripe, attempts, last_outcome, last_round, kind, detail) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    (target.slot, target.epoch, stripe, count, outcome, round_number, kind,
                     None if detail is None else json.dumps(detail, ensure_ascii=False)))


def rank(stripe, history):
    return history.get(stripe.index, {}).get('attempts', 0), stripe.index


def choice(pools, used, history, since_cold):
    """Return the class and stripe for the next attempt of a round.

    Urgent candidates lead, but after ``URGENT_RUN`` consecutive urgent
    attempts a cold candidate must be taken when one is available.  A
    stripe already attempted in this round is not repeated.  Untried
    stripes always sort ahead of previously attempted ones, so a stripe
    re-opened for rework is still reachable but cannot starve cold work;
    within each group, stripes that failed fewer times go first.
    """
    urgent = [stripe for stripe in pools['urgent'] if stripe.index not in used]
    cold = [stripe for stripe in pools['cold'] if stripe.index not in used]
    if not urgent and not cold:
        return None
    if not cold:
        kind = 'urgent'
    elif not urgent or since_cold >= URGENT_RUN:
        kind = 'cold'
    else:
        kind = 'urgent'
    pool = urgent if kind == 'urgent' else cold
    untouched = [stripe for stripe in pool if stripe.index not in history]
    return kind, min(untouched or pool, key=lambda stripe: rank(stripe, history))


def step(view, geometry, media, budget, urgent=None):
    members, target = replacement(view)
    if urgent is not None:
        first, count = urgent
        ensure_plan(view, target)
        view.db.execute('UPDATE rebuild_plan SET urgent_first = ?, urgent_count = ? WHERE member = ?',
                        (first, count, target.slot))
    record_row = ensure_plan(view, target)
    _, in_scope = urgent_scope(geometry, record_row)
    history = attempts(view, target)
    outstanding = pending(view, media, target)
    completed, tried = [], []
    blocked = None
    spent = 0
    since_cold = record_row['since_cold']
    round_number = record_row['rounds'] + 1

    while spent < budget:
        used = {item['stripe'] for item in tried}
        pools = dict(urgent=[stripe for stripe in outstanding if stripe.index in in_scope],
                     cold=[stripe for stripe in outstanding if stripe.index not in in_scope])
        selection = choice(pools, used, history, since_cold)
        if selection is None:
            break
        kind, stripe = selection
        spent += 1
        try:
            rebuilt = Decoder(media, members, stripe).reconstruct(target.slot)
        except LoomError as error:
            detail = dict(code=error.code, **error.details)
            record(view, target, stripe.index, kind, 'blocked', round_number, detail=detail)
            blocked = blocked or detail
            outcome = 'blocked'
        else:
            media.store(target, stripe, rebuilt)
            record(view, target, stripe.index, kind, 'completed', round_number)
            completed.append(stripe.index)
            outstanding = [item for item in outstanding if item.index != stripe.index]
            outcome = 'completed'
        tried.append(dict(stripe=stripe.index, kind=kind, outcome=outcome))
        history.setdefault(stripe.index, dict(attempts=0))['attempts'] += 1
        since_cold = 0 if kind == 'cold' else since_cold + 1

    view.db.execute('UPDATE rebuild_plan SET rounds = rounds + 1, since_cold = ? WHERE member = ?',
                    (since_cold, target.slot))
    if completed:
        view.advance()
    summary = progress(view, geometry, media)
    return append(view, 'step', dict(member=target.slot, epoch=target.epoch, completed=completed,
                                     tried=tried, blocked=blocked, blocked_stripes=summary['blocked'],
                                     remaining=summary['remaining'], urgent=summary['urgent'],
                                     urgent_remaining=summary['urgent_remaining'],
                                     cold_remaining=summary['cold_remaining'], spent=spent,
                                     rounds=summary['rounds'], since_cold=summary['since_cold']))


def activate(view, media):
    members, target = replacement(view)
    if any(member.slot != target.slot and member.state != 'online' for member in members):
        raise conflict('partner_offline', '仍有伙伴成员未在线')
    missing = [stripe.index for stripe in pending(view, media, target)]
    if missing:
        raise conflict('activation_incomplete', '当前版本尚未达到可投用条件',
                       remaining=missing[:8])
    for stripe in view.stripes():
        for member in members:
            observed = media.inspect(member, stripe, physical=member == target)
            if not observed.good:
                raise conflict('activation_incomplete', '当前版本尚未达到可投用条件', stripe=stripe.index,
                               member=member.slot, state=observed.state)
    view.db.execute('DELETE FROM rebuild_attempts WHERE member = ?', (target.slot,))
    view.db.execute('DELETE FROM rebuild_plan WHERE member = ?', (target.slot,))
    return transition(view, target, 'online', 'activate')
