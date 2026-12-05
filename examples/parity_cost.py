"""差量（读改写）与重算（剩余块重算）的读片成本演练。

复算 docs/parity-write-strategy.md 中的全部表格数字。只依赖仓库自身的
几何与条带分组逻辑（loom.geometry、loom.layout），不改动写路径。
任何一处数字与预期不符都会以 AssertionError 非零退出。

运行：python3 -m examples.parity_cost
"""

from loom.geometry import Geometry
from loom.layout import groups

BLOCK_BYTES = 1024
ARRAYS = {'三成员': Geometry(3, 8, BLOCK_BYTES), '六成员': Geometry(6, 8, BLOCK_BYTES)}

PASSED = 0


def check(label, actual, expected):
    global PASSED
    assert actual == expected, f'{label}: 实际 {actual}，预期 {expected}'
    PASSED += 1


def patterns(geometry):
    """四类演练写模式：(名称, 起始逻辑块, 块数)。连续段取三个整条带。"""
    width = geometry.width
    return [
        ('单块覆盖', 0, 1),
        ('跨条带局部覆盖', width - 1, width + 3),
        ('整条带写入', 0, width),
        ('换盘期间连续写一段', 0, 3 * width),
    ]


def covered(geometry, start, count):
    """按写路径的分组逻辑给出 [(条带号, 该条带被覆盖的数据片数 k)]。"""
    addresses = geometry.span(start, count)
    return [(index, len(positions)) for index, positions in groups(geometry, addresses).items()]


def delta_reads(k):
    """差量每条带读片：k 片待覆盖旧数据 + 1 片旧校验。"""
    return k + 1


def reconstruct_reads(geometry, k):
    """重算每条带读片：width - k 片未覆盖旧数据（未分配条带为 0，零填充）。"""
    return geometry.width - k


def decide(geometry, k, *, allocated=True, parity_readable=True,
           covered_old_verifiable=True, uncovered_old_verifiable=True,
           online_members=None):
    """判断边界：按序返回 (策略, 读片数) 或 (策略, 现有错误码)。

    uncovered_old_verifiable=False 表示未覆盖旧片直读失败、且经校验
    重建的产物摘要也不成立，即同一条带上出现第二处故障。
    """
    online = geometry.members if online_members is None else online_members
    if online < geometry.width:
        return ('拒绝', 'write_unavailable')
    if not allocated:
        return ('重算', 0)
    if not uncovered_old_verifiable:
        return ('失败', 'unrecoverable')
    if not parity_readable or not covered_old_verifiable:
        return ('重算', reconstruct_reads(geometry, k))
    delta, reconstruct = delta_reads(k), reconstruct_reads(geometry, k)
    # 持平选重算：少一个旧校验片的核验依赖，故障面更小
    return ('差量', delta) if delta < reconstruct else ('重算', reconstruct)


def report_thresholds():
    print('== 临界点：每条带读片数（差量 k+1，重算 width-k） ==')
    expected = {'三成员': {1: '重算', 2: '重算'},
                '六成员': {1: '差量', 2: '持平→重算', 3: '重算', 4: '重算', 5: '重算'}}
    for name, geometry in ARRAYS.items():
        print(f'{name}（width={geometry.width}）')
        for k in range(1, geometry.width + 1):
            delta, reconstruct = delta_reads(k), reconstruct_reads(geometry, k)
            if delta < reconstruct:
                winner = '差量'
            elif reconstruct < delta:
                winner = '重算'
            else:
                winner = '持平→重算'
            print(f'  k={k}  差量 {delta} 片  重算 {reconstruct} 片  → {winner}')
            check(f'{name} k={k} 占优方', winner, expected[name][k])
    print()


def report_patterns():
    print(f'== 四类写模式的读片合计（块 {BLOCK_BYTES} 字节） ==')
    expected = {
        '三成员': {'单块覆盖': ([1], 2, 1, 1),
                   '跨条带局部覆盖': ([1, 2, 2], 8, 1, 1),
                   '整条带写入': ([2], 3, 0, 0),
                   '换盘期间连续写一段': ([2, 2, 2], 9, 0, 0)},
        '六成员': {'单块覆盖': ([1], 2, 4, 2),
                   '跨条带局部覆盖': ([1, 5, 2], 11, 7, 5),
                   '整条带写入': ([5], 6, 0, 0),
                   '换盘期间连续写一段': ([5, 5, 5], 18, 0, 0)},
    }
    for name, geometry in ARRAYS.items():
        print(f'{name}（width={geometry.width}）')
        for label, start, count in patterns(geometry):
            stripes = covered(geometry, start, count)
            ks = [k for _, k in stripes]
            delta = sum(delta_reads(k) for k in ks)
            reconstruct = sum(reconstruct_reads(geometry, k) for k in ks)
            hybrid = sum(min(delta_reads(k), reconstruct_reads(geometry, k)) for k in ks)
            print(f'  {label} start={start} count={count}  条带 k 序列 {ks}')
            print(f'    差量 {delta} 片（{delta * BLOCK_BYTES} B）  '
                  f'重算 {reconstruct} 片（{reconstruct * BLOCK_BYTES} B）  '
                  f'逐条带取优 {hybrid} 片（{hybrid * BLOCK_BYTES} B）')
            want_ks, want_delta, want_reconstruct, want_hybrid = expected[name][label]
            check(f'{name} {label} k 序列', ks, want_ks)
            check(f'{name} {label} 差量合计', delta, want_delta)
            check(f'{name} {label} 重算合计', reconstruct, want_reconstruct)
            check(f'{name} {label} 逐条带取优合计', hybrid, want_hybrid)
        print()


def report_forced():
    print('== 强制情形：成本倾向差量时仍须重算或以现有错误结束 ==')
    six = ARRAYS['六成员']
    rows = [
        ('六成员 k=1 无故障（对照）', decide(six, 1), ('差量', 2)),
        ('六成员 k=1 未分配条带', decide(six, 1, allocated=False), ('重算', 0)),
        ('六成员 k=1 校验成员离线', decide(six, 1, parity_readable=False), ('重算', 4)),
        ('六成员 k=1 待覆盖旧数据片不可验证',
         decide(six, 1, covered_old_verifiable=False), ('重算', 4)),
        ('六成员 k=1 叠加第二处故障（未覆盖旧片无法重建）',
         decide(six, 1, covered_old_verifiable=False, uncovered_old_verifiable=False),
         ('失败', 'unrecoverable')),
        ('六成员 k=1 两名成员离线',
         decide(six, 1, online_members=six.width - 1), ('拒绝', 'write_unavailable')),
        ('三成员 k=1 无故障（差量永不占优）', decide(ARRAYS['三成员'], 1), ('重算', 1)),
    ]
    for label, actual, want in rows:
        print(f'  {label}  →  {actual[0]}，{actual[1]}')
        check(label, actual, want)
    print()


def report_worst_case():
    print('== 单处摘要核验失败时的每条带读片上限 ==')
    for name, geometry in ARRAYS.items():
        # 重算：未覆盖片直读失败 1 次 + 经校验重建读 members-1 片（loom/decode.py）
        reconstruct_worst = 1 + (geometry.members - 1)
        # 差量：读集内任一片失败则整策略切换，已读 k+1 作废 + 重算 width-k；与 k 无关
        k = 1
        delta_worst = (k + 1) + (geometry.width - k)
        print(f'  {name}：重算最坏 {reconstruct_worst} 片，差量切换最坏 {delta_worst} 片'
              f'（均收敛到 members={geometry.members}）')
        check(f'{name} 重算最坏读片', reconstruct_worst, geometry.members)
        check(f'{name} 差量切换最坏读片', delta_worst, geometry.members)
    print()


def main():
    report_thresholds()
    report_patterns()
    report_forced()
    report_worst_case()
    print(f'全部 {PASSED} 项断言通过。')


if __name__ == '__main__':
    main()
