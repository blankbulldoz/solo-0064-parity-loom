"""可重复执行的断点恢复验证（真实服务 + 临时介质 + 强停重开）。

本脚本刻意不导入任何 loom 模块：条带几何、轮转校验位置、异或方程、字节
摘要和两代预期值都在此独立推导，避免“用被测代码验证被测代码”。验证流程：

  1. 在临时介质上创建 4 成员阵列，先写两条相邻条带（1、2）的旧值；
  2. 独立准备旧、新两组整带预期（数据片段与校验片段都自行算出）；
  3. 让真实 HTTP 服务提交一笔同时部分覆盖两条带的写入（LBA 3..6）；
  4. 分别在两个真实崩溃窗口强停服务：
       - pre_commit ：部分新片已持久化，但目录事务尚未提交；
       - post_commit：目录事务（含回执）已提交，但客户端未收到成功回执；
  5. 从同一目录重开服务，复核整段字节、回执、物理片段与重建读的世代一致性。

任一处混代或时序不符即判失败并以非零状态退出。用法：

    python3 -m examples.recovery
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# --- 独立定义的阵列几何与本演练的地址计划（不引用 loom 源码） ----------------
MEMBERS = 4
WIDTH = MEMBERS - 1          # 每带数据片段数
STRIPES = 6
BLOCK = 8
STRIPE_A = 1                 # 相邻两条带
STRIPE_B = 2
WRITE_START = 3              # 一笔写入同时部分覆盖两条带：3..6
WRITE_COUNT = 4
COVERED = range(WRITE_START, WRITE_START + WRITE_COUNT)

# 独立的逻辑输入：旧、新两组数据值（每块重复一个字节，便于人眼复核）。
OLD_PATTERN = {lba: 0x20 + lba for lba in range(WIDTH * STRIPE_A, WIDTH * (STRIPE_B + 1))}
NEW_PATTERN = {lba: 0xA0 + lba for lba in COVERED}


def parity_slot(stripe):
    """轮转校验成员：条带号对成员数取模（独立推导，与 PROJECT_SPEC 对齐）。"""
    return stripe % MEMBERS


def data_slots(stripe):
    return [slot for slot in range(MEMBERS) if slot != parity_slot(stripe)]


def lba_of(stripe, offset):
    return stripe * WIDTH + offset


def stripe_of(lba):
    return divmod(lba, WIDTH)


def block(value):
    return bytes([value]) * BLOCK


def xor_all(blocks_):
    result = bytearray(BLOCK)
    for piece in blocks_:
        if len(piece) != BLOCK:
            raise AssertionError('片段长度与块大小不符')
        for i, byte in enumerate(piece):
            result[i] ^= byte
    return bytes(result)


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def expected_generation(pattern):
    """根据逻辑输入独立计算两条带在该世代的完整物理片段。"""
    bands = {}
    for stripe in (STRIPE_A, STRIPE_B):
        data_members = data_slots(stripe)
        data_payloads = {}
        for offset, slot in enumerate(data_members):
            lba = lba_of(stripe, offset)
            data_payloads[slot] = block(pattern[lba]) if lba in pattern else bytes(BLOCK)
        fragments = dict(data_payloads)
        fragments[parity_slot(stripe)] = xor_all(data_payloads[slot] for slot in data_members)
        bands[stripe] = fragments
    return bands


OLD_BANDS = expected_generation(OLD_PATTERN)
NEW_BANDS = expected_generation({**OLD_PATTERN, **NEW_PATTERN})


# --- 真实服务子进程 -----------------------------------------------------------
class Service:
    def __init__(self, root, port, barrier=None):
        self.root = Path(root)
        self.port = port
        self.barrier = barrier
        self.process = None

    def start(self, create=False):
        # -P：不把当前目录加入 sys.path，防止临时介质中的植入模块被导入；
        # PYTHONPATH 显式指向受信仓库根，保证能找到 loom 包。
        command = [sys.executable, '-P', '-m', 'loom', '--root', str(self.root),
                   '--port', str(self.port), '--quiet']
        if create:
            command += ['--create', str(MEMBERS), str(STRIPES), str(BLOCK)]
        env = dict(os.environ)
        env['PYTHONPATH'] = str(REPO_ROOT)
        env['PYTHONIOENCODING'] = 'utf-8'
        if self.barrier:
            env['LOOM_FAULT_BARRIER'] = self.barrier
            env['LOOM_FAULT_MARKER_DIR'] = str(self.marker_dir)
        self.process = subprocess.Popen(command, cwd=REPO_ROOT, env=env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True)
        self.wait_ready()
        return self

    @property
    def marker_dir(self):
        return self.root / 'fault-markers'

    def wait_ready(self, timeout=15):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                out, err = self.process.communicate(timeout=5)
                raise RuntimeError(f'服务提前退出 code={self.process.returncode}\nSTDOUT:{out}\nSTDERR:{err}')
            try:
                with urlopen(f'http://127.0.0.1:{self.port}/loom-api/orient', timeout=1) as response:
                    if response.status == 200:
                        return
            except (URLError, OSError) as error:
                last_error = error
            time.sleep(0.05)
        raise RuntimeError(f'服务未在 {timeout}s 内就绪: {last_error}')

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)

    def wait_killed(self, timeout=15):
        """等待故障闸门的 SIGKILL 生效，返回退出码。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code = self.process.poll()
            if code is not None:
                return code
            time.sleep(0.05)
        self.process.kill()
        raise RuntimeError('服务未在闸门处终止')

    # --- HTTP 入口（同源 JSON，与工作台一致） ---
    def request(self, route, body=None, timeout=8):
        url = f'http://127.0.0.1:{self.port}/loom-api/{route}'
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        with urlopen(Request(url, data=data, headers=headers), timeout=timeout) as response:
            return response.status, json.load(response)

    def write(self, start, pattern):
        blocks_ = [block(pattern[lba]).hex() for lba in range(start, start + len(pattern))]
        return self.request('write', dict(start=start, blocks=blocks_))

    def read(self, start, count):
        return self.request(f'read?start={start}&count={count}')[1]['blocks']

    def lane(self, action, member):
        return self.request(action, dict(member=member))


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


# --- 失败收集器：遇到任一不符即整体失败，但尽量多收集证据 ----------------------
class Checks:
    def __init__(self):
        self.failures = []
        self.evidence = []

    def expect(self, condition, name, detail):
        if condition:
            self.evidence.append(f'  [PASS] {name}: {detail}')
        else:
            self.failures.append(f'{name}: {detail}')
            self.evidence.append(f'  [FAIL] {name}: {detail}')

    def section(self, title):
        self.evidence.append(f'-- {title}')


# --- 目录与介质的独立只读取证 -------------------------------------------------
class Forensics:
    def __init__(self, root):
        self.root = Path(root)
        self.db = self.root / 'loom.sqlite3'
        self.media_root = self.root / 'member-media'

    def catalog(self):
        # 普通连接打开实际目录文件：由 SQLite 自行重放 WAL、回滚未提交帧，
        # 只读查询已提交状态，等价于一个独立观察者从磁盘重开目录。
        connection = sqlite3.connect(str(self.db), timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            header = connection.execute('SELECT revision FROM header WHERE id=1').fetchone()
            stripes = {row[0]: dict(token=row[1], revision=row[2],
                                    digests=tuple(json.loads(row[3])))
                       for row in connection.execute('SELECT * FROM stripes')}
            generations = {(row[0], row[1]) for row in
                           connection.execute('SELECT stripe, token FROM generations')}
            receipts = [dict(seq=row[0], revision=row[1], kind=row[2], detail=json.loads(row[3]))
                        for row in connection.execute('SELECT * FROM receipts ORDER BY seq')]
        finally:
            connection.close()
        return dict(revision=header[0], stripes=stripes, generations=generations, receipts=receipts)

    def fragments(self):
        """枚举全部物理片段：{成员: {条带: [(token, 字节)]}}。"""
        found = {slot: {} for slot in range(MEMBERS)}
        for path in sorted(self.media_root.glob('member-*/epoch-*/*.blk')):
            slot = int(path.parent.parent.name.split('-')[1])
            index, token = path.stem.split('-')
            found[slot].setdefault(int(index), []).append((token, path.read_bytes()))
        return found

    def marker(self, name):
        path = self.root / 'fault-markers' / f'{name}.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None


def slot_of_lba(lba):
    stripe, offset = stripe_of(lba)
    return stripe, data_slots(stripe)[offset]


def verify_band_bytes(checks, label, service, bands):
    """通过真实服务读整段逻辑字节，逐块比对独立预期，并校验异或世代一致。"""
    first = STRIPE_A * WIDTH
    blocks_ = service.read(first, WIDTH * 2)
    checks.expect(len(blocks_) == WIDTH * 2, f'{label} 读取块数', f'got={len(blocks_)}')
    for item in blocks_:
        lba = item['lba']
        stripe, slot = slot_of_lba(lba)
        expected_hex = bands[stripe][slot].hex()
        checks.expect(item['hex'] == expected_hex,
                      f'{label} LBA {lba} 字节', f'want={expected_hex} got={item["hex"]}')


def isolated_rebuild_read(checks, label, service, stripe, bands):
    """隔离一个承载该带数据片段的成员，迫使目标块走异或重建再读。"""
    victim = data_slots(stripe)[0]
    service.lane('offline', victim)
    try:
        target_lba = lba_of(stripe, 0)
        item = service.read(target_lba, 1)[0]
        checks.expect(item['source'] == 'reconstructed',
                      f'{label} 成员{victim}隔离后 LBA{target_lba} 来源',
                      f'want=reconstructed got={item["source"]}')
        checks.expect(item['hex'] == bands[stripe][victim].hex(),
                      f'{label} 重建字节与该世代预期一致',
                      f'want={bands[stripe][victim].hex()} got={item["hex"]}')
        # 同带其余在线块仍为直读，且与预期世代一致，防止健康读掩盖混代。
        neighbor = service.read(target_lba + 1, 1)[0]
        neighbor_slot = data_slots(stripe)[1]
        checks.expect(neighbor['source'] == 'direct'
                      and neighbor['hex'] == bands[stripe][neighbor_slot].hex(),
                      f'{label} 在线伙伴直读仍为同一世代',
                      f"source={neighbor['source']} hex={neighbor['hex']}")
    finally:
        service.lane('reattach', victim)


def audit_physical(checks, label, fragments, catalog, bands, uncommitted_tokens):
    """独立核对物理介质：当前世代片段、异或方程、以及未发布孤儿片不被目录引用。

    uncommitted_tokens 是从未进入目录事务的崩溃令牌，必须不在 generations
    世代表中；其余非当前令牌属于已发布过的历史世代，合法地留在世代表与磁盘上。
    """
    current_tokens = {index: meta['token'] for index, meta in catalog['stripes'].items()}
    for stripe in (STRIPE_A, STRIPE_B):
        token = current_tokens.get(stripe)
        checks.expect(token is not None, f'{label} 目录含条带{stripe}当前指针', f'token={token}')
        if token is None:
            continue
        current = {}
        for slot in range(MEMBERS):
            entries = fragments[slot].get(stripe, [])
            match = [payload for candidate, payload in entries if candidate == token]
            checks.expect(len(match) == 1, f'{label} 条带{stripe}成员{slot}当前文件唯一',
                          f'matches={len(match)} 物理文件数={len(entries)}')
            if match:
                current[slot] = match[0]
        if len(current) == MEMBERS:
            checks.expect(xor_all(current[slot] for slot in range(MEMBERS)) == bytes(BLOCK),
                          f'{label} 条带{stripe}当前片段满足异或校验方程', 'xor==0')
            for slot in range(MEMBERS):
                checks.expect(current[slot] == bands[stripe][slot],
                              f'{label} 条带{stripe}成员{slot}当前字节属预期世代',
                              f'want={bands[stripe][slot].hex()} got={current[slot].hex()}')
                checks.expect(digest(current[slot]) == catalog['stripes'][stripe]['digests'][slot],
                              f'{label} 条带{stripe}成员{slot}摘要与目录登记一致', digest(current[slot]))
        # 逐个非当前文件分类：崩溃孤儿必须未发布，历史世代必须已登记，绝不混代。
        for slot in range(MEMBERS):
            for candidate, _payload in fragments[slot].get(stripe, []):
                if candidate == token:
                    continue
                if candidate in uncommitted_tokens:
                    checks.expect((stripe, candidate) not in catalog['generations'],
                                  f'{label} 条带{stripe}崩溃孤儿 {candidate[:8]} 未被目录发布',
                                  'orphan uncommitted')
                else:
                    checks.expect((stripe, candidate) in catalog['generations'],
                                  f'{label} 条带{stripe}历史文件 {candidate[:8]} 有已发布世代记录',
                                  'retained published')


def post_crashing_write(checks, name, service, root):
    """提交会被强停的写入，返回客户端侧观察到的传输失败证据。"""
    try:
        service.write(WRITE_START, NEW_PATTERN)
    except (URLError, HTTPError, ConnectionResetError, OSError, socket.timeout) as error:
        checks.expect(True, f'{name} 客户端未收到成功回执', f'{type(error).__name__}: {error}')
        return type(error).__name__
    checks.expect(False, f'{name} 客户端未收到成功回执', '写入竟然返回了响应，强停未生效')
    return None


# --- 两个崩溃窗口的完整演练 ---------------------------------------------------
def round_pre_commit(root, checks):
    """窗口一：部分新片已持久化，目录尚未提交。"""
    checks.section('窗口一 pre_commit：新片部分落盘、目录未提交')
    port = free_port()
    seed = Service(root, port).start(create=True)
    # 1) 先写两条相邻条带的旧值（整条带写满）。
    seed.write(STRIPE_A * WIDTH, OLD_PATTERN)
    before = Forensics(root).catalog()
    checks.expect(before['revision'] == 1, '旧值发布后的目录修订', f"revision={before['revision']}")
    seed.stop()

    # 2) 武装 pre_commit 闸门，重开真实服务，提交跨带写入并被强停。
    crashed = Service(root, free_port(), barrier='pre_commit').start()
    post_crashing_write(checks, 'pre_commit', crashed, root)
    code = crashed.wait_killed()
    checks.expect(code and code < 0, 'pre_commit 服务被信号强停', f'exit={code}')

    # 3) 进程已死、目录未重开前的独立取证。
    probe = Forensics(root)
    marker = probe.marker('pre_commit')
    checks.expect(marker is not None and marker['barrier'] == 'pre_commit'
                  and marker['persisted_stripe'] == STRIPE_A
                  and marker['pending_stripes'] == [STRIPE_B],
                  'pre_commit 闸门标记证明停在片段落盘后、提交前', json.dumps(marker, ensure_ascii=False))
    dead = probe.catalog()
    checks.expect(dead['revision'] == 1, '强停后目录修订未前进（事务未提交）',
                  f"revision={dead['revision']}")
    write_receipts = [r for r in dead['receipts'] if r['kind'] == 'write']
    checks.expect(len(write_receipts) == 1, '强停后无新写入回执',
                  f'write receipts={len(write_receipts)}')
    fragments = probe.fragments()
    orphan_tokens = set()
    for stripe in (STRIPE_A, STRIPE_B):
        for slot in range(MEMBERS):
            entries = fragments[slot].get(stripe, [])
            current_token = dead['stripes'][stripe]['token']
            extra = [token for token, _ in entries if token != current_token]
            if stripe == STRIPE_A:
                checks.expect(len(extra) == 1,
                              f'pre_commit 条带{stripe}成员{slot}存在一份新代孤儿片',
                              f'files={[t[:8] for t, _ in entries]}')
                orphan_tokens.update(extra)
                if extra:
                    payload = dict(entries)[extra[0]]
                    checks.expect(payload == NEW_BANDS[stripe][slot],
                                  f'pre_commit 孤儿片内容确为新世代（混代探针）',
                                  f'got={payload.hex()}')
            else:
                checks.expect(not extra,
                              f'pre_commit 条带{stripe}成员{slot}尚无新片（第二条带未处理）',
                              f'files={len(entries)}')
    checks.expect(all((STRIPE_A, token) not in dead['generations'] for token in orphan_tokens),
                  'pre_commit 孤儿token均不在目录世代表', f'orphans={len(orphan_tokens)}')

    # 4) 从同一目录重开，复核整段字节仍是旧世代，且重建读不混代。
    reopened = Service(root, free_port()).start()
    verify_band_bytes(checks, 'pre_commit 重开', reopened, OLD_BANDS)
    after = Forensics(root).catalog()
    checks.expect(after['revision'] == 1 and len([r for r in after['receipts'] if r['kind'] == 'write']) == 1,
                  'pre_commit 重开后目录与回执数量保持提交前状态',
                  f"revision={after['revision']}")
    isolated_rebuild_read(checks, 'pre_commit 重开', reopened, STRIPE_A, OLD_BANDS)
    audit_physical(checks, 'pre_commit 重开', Forensics(root).fragments(), after, OLD_BANDS,
                   uncommitted_tokens=orphan_tokens)
    reopened.stop()
    return orphan_tokens


def round_post_commit(root, checks, uncommitted_tokens):
    """窗口二：目录已提交（含回执），客户端未收到成功回执。"""
    checks.section('窗口二 post_commit：目录与回执已提交、应答未发出')
    # 复用窗口一留下的目录：当前为旧世代，且保留 pre_commit 孤儿片。
    port = free_port()
    crashed = Service(root, port, barrier='post_commit').start()
    pre = Forensics(root).catalog()
    baseline_revision = pre['revision']
    baseline_writes = len([r for r in pre['receipts'] if r['kind'] == 'write'])
    checks.expect(baseline_writes == 1, 'post_commit 前只有旧值那一笔写入回执',
                  f'write receipts={baseline_writes}')
    post_crashing_write(checks, 'post_commit', crashed, root)
    code = crashed.wait_killed()
    checks.expect(code and code < 0, 'post_commit 服务被信号强停', f'exit={code}')

    probe = Forensics(root)
    marker = probe.marker('post_commit')
    checks.expect(marker is not None and marker['barrier'] == 'post_commit'
                  and marker['revision'] == baseline_revision + 1
                  and set(marker['versions']) == {str(STRIPE_A), str(STRIPE_B)},
                  'post_commit 闸门标记证明事务已提交、应答未发出',
                  json.dumps(marker, ensure_ascii=False))
    dead = probe.catalog()
    checks.expect(dead['revision'] == baseline_revision + 1, '强停后目录修订恰好前进一次（事务持久）',
                  f"revision={dead['revision']} baseline={baseline_revision}")
    write_receipts = [r for r in dead['receipts'] if r['kind'] == 'write']
    checks.expect(len(write_receipts) == baseline_writes + 1
                  and write_receipts[-1]['revision'] == baseline_revision + 1
                  and write_receipts[-1]['detail']['start'] == WRITE_START
                  and write_receipts[-1]['detail']['count'] == WRITE_COUNT,
                  'post_commit 新写入回执已与目录同事务落盘',
                  json.dumps(write_receipts[-1], ensure_ascii=False))
    # 回执登记的版本令牌必须与目录当前指针、物理文件三者一致。
    receipt_versions = write_receipts[-1]['detail']['versions']
    for stripe in (STRIPE_A, STRIPE_B):
        checks.expect(dead['stripes'][stripe]['token'] == receipt_versions[str(stripe)],
                      f'post_commit 条带{stripe}回执令牌等于目录当前令牌',
                      receipt_versions[str(stripe)][:8])

    # 从同一目录重开：客户端虽未收到应答，但重开后必须读到完整新世代与同一回执。
    reopened = Service(root, free_port()).start()
    verify_band_bytes(checks, 'post_commit 重开', reopened, NEW_BANDS)
    live_receipts = reopened.request('events?after=0&limit=100')[1]['items']
    live_writes = [item for item in live_receipts if item['kind'] == 'write']
    checks.expect(live_writes[-1] == write_receipts[-1],
                  'post_commit 重开后经HTTP取回的回执与落盘回执完全一致',
                  json.dumps(live_writes[-1], ensure_ascii=False))
    isolated_rebuild_read(checks, 'post_commit 重开', reopened, STRIPE_A, NEW_BANDS)
    audit_physical(checks, 'post_commit 重开', Forensics(root).fragments(), dead, NEW_BANDS,
                   uncommitted_tokens=uncommitted_tokens)
    # 窗口一遗留的 pre_commit 孤儿片仍应作为未识别文件存在且不被引用。
    inventory = reopened.request('inventory')[1]['members']
    unrecognized = sum(lane['files']['unrecognized'] for lane in inventory)
    checks.expect(unrecognized >= MEMBERS, 'post_commit 窗口一孤儿片仍隔离为未识别文件、不参与读',
                  f'unrecognized files={unrecognized}')
    reopened.stop()


def self_test_checks_fail(checks):
    """内置负样例：证明校验器本身能抓到混代与时序不符。"""
    checks.section('内置负样例：校验器必须能识别混代与时序不符')
    probe = Checks()
    probe.expect(False, '样例-混代', '模拟新片与旧目录指针并存')
    probe.expect(1 == 2, '样例-时序', '模拟修订未前进却出现回执')
    checks.expect(len(probe.failures) == 2, '负样例被如期判失败', f'failures={len(probe.failures)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--keep', action='store_true', help='保留临时介质目录以便人工复查')
    parser.add_argument('--self-fail', action='store_true',
                        help='注入一条错误的时序预期，验证入口会明确非零失败（负样例）')
    args = parser.parse_args()

    checks = Checks()
    workspace = Path(tempfile.mkdtemp(prefix='loom-recovery-'))
    try:
        orphan_tokens = round_pre_commit(workspace, checks)
        round_post_commit(workspace, checks, orphan_tokens)
        self_test_checks_fail(checks)
        if args.self_fail:
            # 端到端负样例：故意断言一个与真实时序相反的条件。
            checks.expect(False, '负样例-时序注入', '模拟“目录提交后修订却未前进”的不符')
    finally:
        if args.keep:
            print(f'临时介质保留于: {workspace}')
        else:
            shutil.rmtree(workspace, ignore_errors=True)

    report = ['断点恢复验证报告', f'介质根: {workspace}', *checks.evidence]
    if checks.failures:
        report.append(f'\n验证失败，共 {len(checks.failures)} 处不符：')
        report.extend(f'  - {item}' for item in checks.failures)
        print('\n'.join(report))
        return 1
    report.append('\n全部检查通过：两个崩溃窗口重开后均无混代，字节、回执与物理片段世代一致。')
    print('\n'.join(report))
    return 0


REPO_ROOT = Path(__file__).resolve().parent.parent

if __name__ == '__main__':
    raise SystemExit(main())
