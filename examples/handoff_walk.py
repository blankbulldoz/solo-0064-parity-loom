"""三成员阵列到五成员阵列的分批交接演练（HTTP + 真实落盘 + 重启接续）。

覆盖要点：
1. 目标先按相同块大小、覆盖源容量准备好；复制期间源始终是唯一权威布局，可继续写。
2. 一批上限由操作者传入；以逻辑块（LBA）为额度，已复制后被覆盖的地址重新计入额度。
3. 一笔源写入同时覆盖已复制与未复制块，并跨过目标条带边界。
4. 复制进度与阻塞位置持久化，服务重开后接着同一笔交接追平。
5. 源上最后确认的一笔写入在切换后不丢；切换前后普通读写只面对一套权威布局。
6. 源数据暂不可恢复时说明卡在哪段；数据恢复后继续同一笔交接直到投用。
"""

import argparse
import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from loom.geometry import Geometry
from loom.service import Array
from loom.web import Server

BLOCK = 16
SOURCE = Geometry(3, 8, BLOCK)          # 3 成员、8 条带、宽 2 -> 16 个逻辑块
TARGET_MEMBERS = 5                      # 5 成员、宽 4 -> 4 条带同样覆盖 16 块


def say(title, payload):
    print(f'\n== {title} ==')
    print(json.dumps(payload, ensure_ascii=False, indent=2))


@contextmanager
def station(root):
    array = Array(root)
    with Server(array, 0, quiet=True) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .025}, daemon=True)
        thread.start()
        try:
            yield array, f'http://127.0.0.1:{server.server_address[1]}'
        finally:
            server.shutdown()
            thread.join()


def request(url, route, body=None):
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    data = json.dumps(body).encode() if body is not None else None
    req = Request(f'{url}/loom-api/{route}', data=data,
                  headers={'Content-Type': 'application/json'})
    try:
        with urlopen(req, timeout=5) as response:
            return response.status, json.load(response)
    except HTTPError as failure:
        with failure:
            return failure.code, json.load(failure)


def block(byte):
    return bytes([byte]).hex() * BLOCK


def corrupt_two_fragments(array, source_stripe):
    """让源阵列某个条带的两个片段不可信，构造单条带不可恢复的现场。"""
    with array.catalog.transaction() as view:
        members = view.members()
        stripe = view.stripe(source_stripe)
    for slot in (0, 1):
        path = array.media.path(members[slot], stripe)
        path.write_bytes(bytes((slot + 0x70,) * BLOCK))


def run(root):
    # ---- 建立源阵列并写入 16 个逻辑块（全部条带发布）--------------------------
    array = Array(root, SOURCE)
    initial = [bytes((lba + 1,) * BLOCK) for lba in range(SOURCE.blocks)]
    array.write(0, initial, 0)
    baseline = array.read(0, SOURCE.blocks)
    say('源阵列概况', array.orient())

    with station(root) as (live, url):
        # ---- 1. 建立五成员目标交接作业 --------------------------------------
        status, begin = request(url, 'handoff-begin', dict(members=TARGET_MEMBERS))
        assert status == 200, begin
        say('建立交接（目标 5 成员、相同块大小、容量覆盖源）', begin['detail'])
        status, progress = request(url, 'handoff-progress')
        assert progress['target'] == {'members': 5, 'stripes': 4, 'block_bytes': BLOCK}
        assert progress['blocks']['outstanding'] == SOURCE.blocks

        # ---- 2. 首批复制 4 个 LBA（预算=4）：正好填满目标条带 0 ---------------
        status, first = request(url, 'handoff-step', dict(budget=4))
        assert status == 200 and first['detail']['spent'] == 4
        assert first['detail']['completed'] == [0, 1, 2, 3]
        assert first['detail']['target_stripes'] == [0]
        say('第一批（预算 4）', first['detail'])

        # 复制期间普通读仍只面对源这一套权威布局
        served = request(url, 'read?start=0&count=4')[1]['blocks']
        assert [b['hex'] for b in served] == [b['hex'] for b in baseline['blocks'][:4]]
        assert all(b['stripe'] in (0, 1) for b in served)  # 仍是源（3 成员）条带号

        # ---- 3. 一笔写入同时覆盖已复制 LBA3 与未复制 LBA4，跨过目标边界 ------
        # 目标宽 4：LBA3 属于目标条带 0，LBA4 属于目标条带 1，写入跨目标条带边界；
        # 源宽 2：LBA3、LBA4 分属源条带 1、2，同样跨源条带。
        status, write = request(url, 'write',
                                dict(start=3, blocks=[block(0xAA), block(0xBB)]))
        assert status == 200, write
        say('复制期间源继续写：LBA3=aa（已复制）LBA4=bb（未复制），跨目标条带边界',
            write['detail'])
        progress = request(url, 'handoff-progress')[1]
        assert progress['blocks']['copied'] == 4 and progress['blocks']['dirty'] == 2
        say('写入后的交接进度（LBA3 重新计入待追平额度）', progress['blocks'])

        # ---- 4. 第二批预算 6：LBA3 重算额度，实际够 5 个 LBA，触及目标条带1 --
        status, second = request(url, 'handoff-step', dict(budget=6))
        assert status == 200
        assert second['detail']['spent'] == 5
        assert second['detail']['completed'] == [3, 4, 5, 6, 7]
        assert second['detail']['target_stripes'] == [0, 1]
        say('第二批（预算 6，实际花 5；含被覆盖的 LBA3 重复制）', second['detail'])

        # ---- 5. 制造源条带 4（LBA8、9）双片段不可信，交接应停在该段 ----------
        corrupt_two_fragments(live, 4)
        status, blocked_step = request(url, 'handoff-step', dict(budget=128))
        assert status == 200
        blocked = blocked_step['detail']['blocked']
        assert blocked['source_stripe'] == 4 and blocked['lba'] == 8
        assert blocked['target_stripe'] == 2 and blocked['code'] == 'unrecoverable'
        say('源数据暂不可恢复：交接停在源条带 4 / LBA8 / 目标条带 2', blocked)
        progress = request(url, 'handoff-progress')[1]
        say('阻塞持久化后的进度', progress['blocks'])
        assert progress['blocked']['lba'] == 8

        # 阻塞期间源上已确认的写入仍成立（写到健康条带）
        status, last_write = request(url, 'write',
                                     dict(start=10, blocks=[block(0xCC), block(0xDD)]))
        assert status == 200
        last_revision = last_write['revision']
        say('阻塞期间源仍接受并确认写入（LBA10=cc、LBA11=dd）',
            dict(revision=last_revision, versions=last_write['detail']['versions']))

    # ---- 6. 服务重开：进度与阻塞位置从 SQLite 接上 ---------------------------
    with station(root) as (reopened, url):
        progress = request(url, 'handoff-progress')[1]
        say('服务重开后的交接状态（同一笔作业）',
            dict(state=progress['state'], blocks=progress['blocks'],
                 blocked_lba=progress['blocked']['lba'],
                 blocked_source_stripe=progress['blocked']['source_stripe']))
        assert progress['state'] == 'copying' and progress['blocked']['lba'] == 8
        # 重开后普通读写仍是源布局，已确认写入不丢
        check = request(url, 'read?start=10&count=2')[1]['blocks']
        assert [b['hex'][:2] for b in check] == ['cc', 'dd']

        # ---- 7. 数据恢复：用已知值重写源条带 4（LBA8、9）--------------------
        status, recovery = request(url, 'write',
                                   dict(start=8, blocks=[block(9), block(10)]))
        assert status == 200
        say('源条带 4 数据恢复（重写 LBA8、9）', recovery['detail'])

        status, resumed = request(url, 'handoff-step', dict(budget=128))
        assert status == 200 and resumed['detail']['blocked'] is None
        say('恢复后继续同一笔交接', dict(spent=resumed['detail']['spent'],
                                         completed=resumed['detail']['completed'],
                                         target_stripes=resumed['detail']['target_stripes']))
        outstanding = request(url, 'handoff-progress')[1]['blocks']['outstanding']
        if outstanding:
            request(url, 'handoff-step', dict(budget=128))
        final_progress = request(url, 'handoff-progress')[1]
        assert final_progress['blocks']['outstanding'] == 0
        assert final_progress['blocked'] is None
        say('追平后的进度', final_progress['blocks'])

        # 未追平前尝试切换会被拒绝
        # （此处已追平，改用空作业/参数边界的错误码在其它演练覆盖）

        # ---- 8. 原子切换：此后权威布局为五成员，逻辑地址不变 -----------------
        status, cutover = request(url, 'handoff-cutover', {})
        assert status == 200
        say('切换完成', cutover['detail'])
        orient = request(url, 'orient')[1]
        assert orient['geometry']['members'] == 5
        assert orient['geometry']['block_bytes'] == BLOCK
        assert orient['blocks'] == SOURCE.blocks
        say('切换后的阵列几何（逻辑容量与块大小不变）',
            dict(geometry=orient['geometry'], logical_blocks=orient['blocks']))

        # 同一套逻辑地址读出全部预期字节，含最后确认的 cc/dd 与 aa/bb
        data = request(url, f'read?start=0&count={SOURCE.blocks}')[1]['blocks']
        actual = {b['lba']: b['hex'][:2] for b in data}
        expect = {lba: f'{lba + 1:02x}' for lba in range(SOURCE.blocks)}
        expect.update({3: 'aa', 4: 'bb', 8: '09', 9: '0a', 10: 'cc', 11: 'dd'})
        assert actual == expect, (actual, expect)
        say('切换后按原逻辑地址读回全部 16 块', actual)

        # 切换后新布局上的写入与回读（轮转校验位置已按 5 成员重排）
        status, post = request(url, 'write', dict(start=0, blocks=[block(0xEE)]))
        assert status == 200
        back = request(url, 'read?start=0&count=1')[1]['blocks'][0]
        assert back['hex'][:2] == 'ee'
        mapping = request(url, 'map?first=0&count=1')[1]['stripes'][0]
        parity_slot = next(f['member'] for f in mapping['fragments'] if f['role'] == 'parity')
        say('切换后写入并回读，条带按 5 成员轮转校验',
            dict(read_back=back['hex'][:2], stripe0_parity_member=parity_slot))

    # ---- 9. 再重开一次：新阵列自身可独立打开，历史作业留痕 --------------------
    with station(root) as (_, url):
        orient = request(url, 'orient')[1]
        assert orient['geometry']['members'] == 5
        assert request(url, 'read?start=0&count=1')[1]['blocks'][0]['hex'][:2] == 'ee'
        say('再次重开：五成员阵列独立服务，切换成果保留', orient['geometry'])

    print('\nHANDOFF WALK OK：三成员 -> 五成员分批交接全部断言通过。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, help='指定状态根（默认使用临时目录）')
    args = parser.parse_args()
    if args.root:
        run(args.root.resolve())
    else:
        with TemporaryDirectory(prefix='loom-handoff-') as directory:
            run(Path(directory))


if __name__ == '__main__':
    main()
