"""机柜换线排程演练（只读）。

值班员给出待停用成员、各成员可选时段、每个时段的容量、允许先修的条带以及
每个时段前可用的修复名额。本模块只在目录/介质快照上推演，不改变阵列原状：

- 排程前按介质实测判断每个已发布条带在各停用集合下是否还能重建
  （单异或校验：未知片段不超过一个才可重建）；
- 每个时段按其中的停用同时发生检查，时段结束后成员按原状态恢复可用；
- 排在下一段前的修复只能用那时可读的片段，即同条带其余片段全部有效；
- 计划尽量多覆盖待办成员，覆盖数相同时优先少修复，再按确定性次序打破平局。
"""

from .errors import invalid

MAX_WINDOWS = 8
MAX_TARGETS = 6
MAX_QUOTA = 128


def parse_request(body, geometry):
    if not isinstance(body, dict):
        raise invalid('请求体须为 JSON 对象')
    windows = _windows(body)
    targets = _targets(body, geometry)
    allowed = _repair_stripes(body, geometry)
    valid = {window['index'] for window in windows}
    for member, choices in targets:
        if len(set(choices)) != len(choices):
            raise invalid(f'成员 {member} 的可选时段不能重复')
        if any(choice not in valid for choice in choices):
            raise invalid(f'成员 {member} 引用了不存在的时段')
    return windows, targets, allowed


def _windows(body):
    entries = body.get('windows')
    if not isinstance(entries, list) or not entries:
        raise invalid('windows 须为非空数组')
    if len(entries) > MAX_WINDOWS:
        raise invalid(f'排程时段至多 {MAX_WINDOWS} 个')
    windows = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise invalid('windows 每项须为对象')
        capacity = entry.get('capacity')
        if type(capacity) is not int or not 1 <= capacity <= MAX_TARGETS:
            raise invalid('时段容量须为 1 至待办上限之间的整数')
        quota = entry.get('repair_quota')
        if type(quota) is not int or not 0 <= quota <= MAX_QUOTA:
            raise invalid(f'修复名额须为 0 至 {MAX_QUOTA} 之间的整数')
        name = entry.get('name')
        if name is not None and not isinstance(name, str):
            raise invalid('时段名称须为字符串')
        windows.append(dict(index=index, name=name or f'时段 {index}',
                            capacity=capacity, repair_quota=quota))
    return windows


def _targets(body, geometry):
    entries = body.get('members')
    if not isinstance(entries, list) or not entries:
        raise invalid('members 须为非空数组')
    if len(entries) > MAX_TARGETS:
        raise invalid(f'待停用成员至多 {MAX_TARGETS} 个')
    targets = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise invalid('members 每项须为对象')
        member = entry.get('member')
        if type(member) is not int or not 0 <= member < geometry.members:
            raise invalid('待停用成员编号超出阵列范围')
        choices = entry.get('windows')
        if not isinstance(choices, list) or not choices:
            raise invalid('每个待停用成员须给出非空可选时段')
        if any(type(item) is not int for item in choices):
            raise invalid('成员可选时段须为整数索引数组')
        targets.append((member, tuple(sorted(choices))))
    if len({member for member, _ in targets}) != len(targets):
        raise invalid('待停用成员不能重复')
    return tuple(targets)


def _repair_stripes(body, geometry):
    entries = body.get('repair_stripes')
    if not isinstance(entries, list):
        raise invalid('repair_stripes 须为条带编号数组')
    if len(entries) > geometry.stripes:
        raise invalid('允许先修的条带数量超出阵列条带数')
    allowed = set()
    for item in entries:
        if type(item) is not int or not 0 <= item < geometry.stripes:
            raise invalid('允许先修的条带编号超出阵列范围')
        allowed.add(item)
    return frozenset(allowed)


def preflight(geometry, media, members, stripes):
    """逐条带介质实测：坏片、各坏槽可修性，以及每个成员加入停用集合后能否重建。"""
    assessment = []
    for stripe in stripes:
        observed = {member.slot: media.inspect(member, stripe, physical=True) for member in members}
        bad = frozenset(slot for slot, item in observed.items() if not item.good)
        # 某坏槽可先修，当且仅当它在线且同条带其余片段全部物理有效（修复时均可读）。
        slot_repairable = {
            slot: members[slot].state == 'online' and all(
                observed[other].good for other in observed if other != slot)
            for slot in bad
        }
        rebuild = {}
        for member in members:
            unknown = bad | (frozenset() if member.slot in bad else frozenset((member.slot,)))
            rebuild[member.slot] = dict(rebuildable=len(unknown) <= 1,
                                        reason=None if len(unknown) <= 1 else 'multi_unknown',
                                        unknown=sorted(unknown))
        assessment.append(dict(stripe=stripe.index, version=stripe.token, bad=bad,
                               slot_repairable=slot_repairable, rebuild=rebuild))
    return assessment


def _requirements(assessment, allowed, member):
    """成员单独停用所需的前置修复条带，以及最先卡住的条带。

    停用成员 m 时，条带的未知片段为现役坏片成员与 m 的并集；m 自身的坏片在停用后
    仍只算一个未知片段，可由校验重建，无需先修。需要先修的是同条带上除 m 外的坏片，
    且修复要求该坏槽在线、其余片段（含 m 的物理片段）可读。
    """
    required = set()
    blocker = None
    for item in assessment:
        index = item['stripe']
        others = item['bad'] - frozenset((member,))
        if not others:
            continue  # 唯一未知来自停用成员自身（或条带完好），校验可重建。
        if index not in allowed:
            blocker = blocker or dict(stripe=index, code='repair_stripe_not_allowed',
                                      reason=f'条带 {index} 不在允许先修范围')
        elif len(others) > 1 or not all(item['slot_repairable'].get(slot) for slot in others):
            blocker = blocker or dict(stripe=index, code='stripe_unrepairable',
                                      reason=f"条带 {index} 在停用成员 {member} 之外仍有 "
                                             f"{len(others)} 处坏片，无法先修到单一未知")
        else:
            required.add(index)
    return frozenset(required), blocker


def _combo_feasible(assessment, repaired_stripes, offline):
    """模拟一组成员在某时段同时停用，逐条带检查未知片段是否不超过一个。

    repaired_stripes 是已完成先修的条带，其中坏片已消除；其余条带的未知片段为
    现役坏片成员与本时段停用成员的并集。停用成员即使介质完好也不可读，因此
    两名成员同时停用必然在每条带上产生两个未知片段，单异或校验无法重建。
    """
    offline = frozenset(offline)
    blocked = None
    for item in assessment:
        if item['stripe'] in repaired_stripes:
            unknown = offline
        else:
            unknown = item['bad'] | offline
        if len(unknown) > 1 and blocked is None:
            blocked = item['stripe']
    return blocked


def _earliest_deadline(deadlines, quotas, upto):
    """把修复条带按截止期排进 0..upto 各段前的名额（最早截止优先）。

    deadlines 把条带映射到它最晚必须完成的时段；只使用不晚于该时段的名额。
    返回每段安排的条带列表，名额不足时返回 None。
    """
    groups = [set() for _ in quotas]
    for stripe in sorted(deadlines, key=lambda key: (deadlines[key], key)):
        deadline = min(deadlines[stripe], upto)
        for phase in range(deadline + 1):
            if len(groups[phase]) < quotas[phase]:
                groups[phase].add(stripe)
                break
        else:
            return None
    return [sorted(group) for group in groups]


def _first_blocker(member, choices, requirements, windows, assessment, plan_by_window):
    """对未排成员逐可选时段定位最先卡住的条带或时段约束。

    plan_by_window 把时段索引映射到该时段最优计划里已安排的停用成员，
    用于区分容量竞争与单异或校验下的双离线冲突。
    """
    required, stripe_blocker = requirements[member]
    for phase in choices:
        window = windows[phase]
        if stripe_blocker is not None:
            return dict(window=phase, **stripe_blocker)
        if window['repair_quota'] == 0 and required:
            stripe = min(required)
            return dict(code='repair_quota_exhausted', window=phase, stripe=stripe,
                        reason=f'时段 {phase} 前没有修复名额，条带 {stripe} 无法先修')
        occupants = plan_by_window.get(phase, ())
        if len(occupants) >= window['capacity']:
            return dict(code='window_capacity', window=phase, stripe=None,
                        reason=f'时段 {phase} 容量 {window["capacity"]} 已被成员 '
                               f'{", ".join(map(str, occupants))} 占用')
        if occupants:
            blocked_stripe = _combo_feasible(assessment, required,
                                             frozenset(occupants) | frozenset((member,)))
            if blocked_stripe is not None:
                return dict(code='simultaneous_offline', window=phase, stripe=blocked_stripe,
                            reason=f'与成员 {", ".join(map(str, occupants))} 同时停用时，条带 '
                                   f'{blocked_stripe} 出现两个未知片段，单异或无法重建')
    return dict(code='no_window', window=choices[0], stripe=None,
                reason='所有可选时段的先修或容量约束均无法满足')


def plan(geometry, media, members, stripes, body):
    windows, targets, allowed = parse_request(body, geometry)
    offline_members = {member.slot for member in members if member.state != 'online'}
    bad_targets = sorted(slot for slot, _ in targets if slot in offline_members)
    if bad_targets:
        raise invalid(f"成员 {', '.join(map(str, bad_targets))} 当前不在线，不能列入停用计划")

    assessment = preflight(geometry, media, members, stripes)
    requirements = {member: _requirements(assessment, allowed, member) for member, _ in targets}
    count = len(windows)
    quotas = [window['repair_quota'] for window in windows]
    choices = {member: set(options) for member, options in targets}
    memo = {}

    def search(phase, committed, scheduled):
        """committed: 已承诺先修条带 -> 最晚必须完成的时段；scheduled: 已安排停用的成员。"""
        key = (phase, tuple(sorted(committed.items())), tuple(sorted(scheduled)))
        if key in memo:
            return memo[key]
        if phase == count:
            memo[key] = (0, 0, ())
            return memo[key]
        # 选项一：本时段不安排停用，空转推进到下一时段（保留已承诺修复，
        # 空转段的名额仍可被 EDF 用于更早完成承诺修复）。
        idle = search(phase + 1, committed, scheduled)
        options = [(idle[0], idle[1], idle[2])]
        eligible = sorted(member for member, _ in targets
                          if phase in choices[member] and member not in scheduled)
        capacity = windows[phase]['capacity']
        for size in range(1, min(capacity, len(eligible)) + 1):
            for combo in _combinations(eligible, size):
                offline = frozenset(combo)
                deadlines = dict(committed)
                fresh = set()
                blocked = False
                for member in combo:
                    required, stripe_blocker = requirements[member]
                    if stripe_blocker is not None:
                        blocked = True
                        break
                    for stripe in required:
                        if stripe not in deadlines:
                            fresh.add(stripe)
                        # 同一条带服务多个停用成员时，截止期取它最早被需要的时段。
                        deadlines[stripe] = min(deadlines.get(stripe, phase), phase)
                if blocked:
                    continue
                # 先修条带必须能在本时段前的名额里完成（最早截止优先）。
                if _earliest_deadline(deadlines, quotas, phase) is None:
                    continue
                # 再用修复后的条带集合检查同时停用是否仍可重建。
                if _combo_feasible(assessment, frozenset(deadlines), offline) is not None:
                    continue
                node = (phase, combo)
                deeper = search(phase + 1, deadlines, scheduled | frozenset(combo))
                options.append((len(combo) + deeper[0], len(fresh) + deeper[1],
                                (node,) + deeper[2]))
        best = max(options, key=lambda item: (item[0], -item[1], _tie_key(item[2])))
        memo[key] = best
        return best

    coverage, repair_total, nodes = search(0, {}, frozenset())
    assigned = {member for _, combo in nodes for member in combo}

    # 汇总最优计划里所有承诺修复及其截止时段，统一做一次完整 EDF 排布。
    # 同一条带被多个成员需要时，截止期取最早被需要的时段。
    final_deadlines = {}
    for phase, combo in nodes:
        for member in combo:
            for stripe in requirements[member][0]:
                final_deadlines[stripe] = min(final_deadlines.get(stripe, phase), phase)
    placements = _earliest_deadline(final_deadlines, quotas, count - 1) if final_deadlines \
        else [[] for _ in windows]

    schedule = []
    repaired_so_far = set()
    plan_by_window = {phase: combo for phase, combo in nodes}
    for window in windows:
        node = next((node for node in nodes if node[0] == window['index']), None)
        pre_repairs = placements[window['index']]
        repaired_so_far.update(pre_repairs)
        combo = list(node[1]) if node else []
        blocked = _combo_feasible(assessment, frozenset(repaired_so_far),
                                  frozenset(combo)) if combo else None
        schedule.append(dict(index=window['index'], name=window['name'],
                             capacity=window['capacity'], repair_quota=window['repair_quota'],
                             pre_repairs=pre_repairs, members=combo,
                             check=('pass' if blocked is None else 'blocked'),
                             blocked_stripe=blocked))

    unscheduled = []
    for member, member_choices in targets:
        if member in assigned:
            continue
        unscheduled.append(dict(member=member,
                                blocker=_first_blocker(member, member_choices, requirements,
                                                       windows, assessment, plan_by_window)))

    return dict(covered=coverage, total=len(targets), repair_count=repair_total,
                windows=schedule, unscheduled=unscheduled,
                stripe_assessment=[_assessment_item(item, members) for item in assessment])


def _tie_key(nodes):
    return tuple((phase, tuple(combo)) for phase, combo in nodes)


def _combinations(items, size):
    if size == 0:
        yield ()
        return
    for index in range(len(items) - size + 1):
        for rest in _combinations(items[index + 1:], size - 1):
            yield (items[index],) + rest


def _assessment_item(item, members):
    repairable_slots = sorted(slot for slot, ok in item['slot_repairable'].items() if ok)
    return dict(stripe=item['stripe'], version=item['version'], bad=sorted(item['bad']),
                repairable=bool(repairable_slots),
                repair_member=repairable_slots[0] if repairable_slots else None,
                slot_repairable={str(slot): ok for slot, ok in item['slot_repairable'].items()},
                members=[dict(member=member.slot, **item['rebuild'][member.slot])
                         for member in members])
