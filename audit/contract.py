"""独立于栅衡映射实现的物理布局预言机（contract oracle）。

本模块只依赖 Python 标准库，**不导入 ``loom`` 包，也不读取任何映射 API 的输出**。
所有期望都来自仓库契约（``PROJECT_SPEC.md`` / ``README.md`` 的“几何与介质”一节）
以及本次核对自选并写入的输入：

* 校验成员 = ``条带号 % 成员数``；
* 数据槽 = 除校验成员外的成员编号，按编号递增；
* 逻辑地址从 0 起，``条带 = lba // (成员数 - 1)``，``槽内偏移 = lba % (成员数 - 1)``；
* 校验字节 = 同条带全部数据片段逐字节 XOR；
* 未发布条带没有目录指针、没有片段文件，逻辑读为隐式零；显式写入全零仍发布真实文件。

场景运行器把本模块的结论与真实 ``loom.service.Array`` 的读写结果并排比对，
任何一边的偏差都能落到具体逻辑地址、具体成员目录文件和具体校验字节。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 仓库契约中的物理文件命名：member-media/member-NN/epoch-NNNNNN/SSSSS-<32hex token>.blk
_FRAGMENT_RE = re.compile(r"epoch-(\d{6,})/(\d{5})-([0-9a-f]{32})\.blk\Z")
_LANE_RE = re.compile(r"member-(\d{2})\Z")

AUDIT_SCHEMA = "parity-loom-physical-audit/1"

# 选定的“相邻数据槽对调”证据输入：条带 0 的前两个数据槽在两种成员数下都是
# 成员 1（LBA 0）与成员 2（LBA 1，因为条带 0 的校验槽是成员 0）。
PAIR_A_MARKER = 0xAA  # LBA 0 -> 契约成员 1 的值
PAIR_B_MARKER = 0x55  # LBA 1 -> 契约成员 2 的值
INTACT_C_MARKER = 0xC3  # LBA 2 -> 契约成员 3（双片故障时的完好数据槽）
CROSS_D_MARKER = 0xD4  # 条带 1 首个 LBA（lba == width）-> 契约成员 0
FAULT_MARKER_1 = 0xDE
FAULT_MARKER_2 = 0xED
SWAP_MARKERS = (PAIR_A_MARKER, PAIR_B_MARKER)

# 故障/映射规则索引：报告与证据用同一套 rule_id 定位失效环节。
RULE_CATALOG: list[dict[str, str]] = [
    {
        "rule_id": "R1_PLACEMENT",
        "layer": "物理映射",
        "statement": "LBA 经 divmod(width) 定位条带与偏移；校验成员=s%N；数据槽=其余成员编号升序；"
        "每个逻辑块的字节必须出现在契约成员的当前版本片段文件中。",
        "failure_evidence": "某 LBA 的期望字节在契约成员文件中缺失/不符，或在相邻成员文件中出现；"
        "可进一步诊断为 adjacent_data_slot_transposition。",
    },
    {
        "rule_id": "R2_PARITY_EQUATION",
        "layer": "编码校验",
        "statement": "校验槽字节等于同条带全部数据槽逐字节 XOR；指定校验位置的方程必须成立。",
        "failure_evidence": "parity_file_hex 与 xor_of_data_files_hex 不一致；注意 XOR 与槽序无关，"
        "所以相邻数据槽对调时本规则仍可能成立——它不能替代 R1。",
    },
    {
        "rule_id": "R3_PUBLISH",
        "layer": "目录发布",
        "statement": "每次写入为涉及条带生成新 token，向在线成员写完整新代片段，并在一个 SQLite 事务"
        "发布指针与各槽摘要；显式全零载荷同样落盘为真实零字节文件。",
        "failure_evidence": "catalog 有条带指针但契约当前路径文件不存在/长度不符/摘要不符，"
        "或显式零块在文件中不是零字节。",
    },
    {
        "rule_id": "R4_IMPLICIT_ZERO",
        "layer": "未发布零",
        "statement": "目录无条带记录且任何成员目录都没有该条带文件时，逻辑读返回隐式零，"
        "loom 来源标记为 implicit、version 为 null。",
        "failure_evidence": "未发布条带却存在片段文件/目录指针，或读取结果不是全零/来源不是 implicit。",
    },
    {
        "rule_id": "R5_DIRECT_READ",
        "layer": "前台读取",
        "statement": "目标槽当前片段摘要可信时直接返回 direct，读取路径不要求同条带其他槽可信。",
        "failure_evidence": "目标文件字节与摘要均可信却返回 reconstructed/失败，或来源标记错误。",
    },
    {
        "rule_id": "R6_SINGLE_REBUILD",
        "layer": "校验重建",
        "statement": "目标槽不可读、其余全部片段可信时，用其余片段 XOR 重建并核对目标摘要，"
        "读取来源为 reconstructed，字节等于写入值。",
        "failure_evidence": "单片失效时重建结果与自选输入不符，或 loom 未走重建/报错。",
    },
    {
        "rule_id": "R7_MULTI_FAULT_DIRECT",
        "layer": "多片故障边界",
        "statement": "同条带已有两片（或更多）不可信时，只要本次请求的目标槽自身完好，"
        "仍必须 direct 返回该块。",
        "failure_evidence": "双片故障下请求完好数据槽却被整读路径连累失败。",
    },
    {
        "rule_id": "R8_UNRECOVERABLE",
        "layer": "不可恢复边界",
        "statement": "目标槽不可信且重建所需的任一其他片段也不可信时，读取以 unrecoverable 失败，"
        "details 给出 stripe/target/unavailable；按块迭代的整次读取请求在首个不可恢复目标处失败。",
        "failure_evidence": "双片故障下请求损坏槽时未返回 unrecoverable，或 details 定位不到"
        "具体条带/目标成员/坏槽状态。",
    },
    {
        "rule_id": "R9_CROSS_STRIPE",
        "layer": "条带隔离",
        "statement": "片段失效只属于其所属条带；对其他条带的请求按目标槽自身健康度直接服务，"
        "不受邻条带故障影响。",
        "failure_evidence": "条带 A 的坏片导致条带 B 的完好请求失败，或被错误标记为重建。",
    },
    {
        "rule_id": "R10_SWAP_BLIND_SPOT",
        "layer": "验证独立性",
        "statement": "若写路径与读路径共用同一套被对调的相邻槽序，普通写后读会逐块全对；"
        "只有用契约公式独立核对成员文件字节才能抓到布局对调。",
        "failure_evidence": "变异映射下写后读全对，但独立布局核对报 adjacent_data_slot_transposition。",
    },
]


@dataclass(frozen=True)
class Spec:
    """契约几何（与 loom.geometry.Geometry 同形，但由核对套件独立定义）。"""

    members: int
    stripes: int
    block_bytes: int

    @property
    def width(self) -> int:
        return self.members - 1

    @property
    def capacity(self) -> int:
        return self.stripes * self.width

    def parity_member(self, stripe: int) -> int:
        return stripe % self.members

    def data_members(self, stripe: int) -> tuple[int, ...]:
        parity = self.parity_member(stripe)
        return tuple(member for member in range(self.members) if member != parity)

    def locate_lba(self, lba: int) -> tuple[int, int]:
        return divmod(lba, self.width)

    def lba_member(self, lba: int) -> int:
        stripe, offset = self.locate_lba(lba)
        return self.data_members(stripe)[offset]

    def stripe_lbas(self, stripe: int) -> list[int]:
        base = stripe * self.width
        return [base + offset for offset in range(self.width)]

    def pair(self) -> dict[str, Any]:
        """本次核对共用的选定对：条带 0 相邻数据槽 LBA0/LBA1。"""
        return {
            "lba_a": 0,
            "stripe_a": 0,
            "offset_a": 0,
            "member_a": self.data_members(0)[0],
            "value_a_hex": (bytes([PAIR_A_MARKER]) * self.block_bytes).hex(),
            "marker_a": f"0x{PAIR_A_MARKER:02x}",
            "lba_b": 1,
            "stripe_b": 0,
            "offset_b": 1,
            "member_b": self.data_members(0)[1],
            "value_b_hex": (bytes([PAIR_B_MARKER]) * self.block_bytes).hex(),
            "marker_b": f"0x{PAIR_B_MARKER:02x}",
        }


def xor_bytes(parts: list[bytes], size: int) -> bytes:
    """逐字节 XOR；长度不一致直接抛错，避免把截断文件当片段。"""
    parity = bytearray(size)
    for part in parts:
        if len(part) != size:
            raise ValueError(f"片段长度 {len(part)} 与块大小 {size} 不一致")
        for index, byte in enumerate(part):
            parity[index] ^= byte
    return bytes(parity)


def sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def pair_value(marker: int, size: int) -> bytes:
    return bytes([marker & 0xFF]) * size


def pattern_value(lba: int, size: int) -> bytes:
    """按 LBA 与字节位置生成确定性、可辨认的填充（无随机数，证据可复现）。"""
    return bytes(((lba * 31 + index * 7 + 0x40) & 0xFF) for index in range(size))


def rotation_value(lba: int, size: int, zero_lbas: set[int] | tuple[int, ...]) -> bytes:
    """轮换/零块阵列的自选载荷：固定对调标记 + 显式零 + 地址派生图案。"""
    if lba == 0:
        return pair_value(PAIR_A_MARKER, size)
    if lba == 1:
        return pair_value(PAIR_B_MARKER, size)
    if lba in set(zero_lbas):
        return bytes(size)
    return pattern_value(lba, size)


def fault_seed_value(lba: int, size: int, width: int) -> bytes:
    """故障矩阵阵列的自选载荷：保留选定对，并给完好槽/跨条带槽各自的标记值。"""
    if lba == 0:
        return pair_value(PAIR_A_MARKER, size)
    if lba == 1:
        return pair_value(PAIR_B_MARKER, size)
    if lba == 2:
        return pair_value(INTACT_C_MARKER, size)
    if lba == width:  # 条带 1 的第一个 LBA，契约落在成员 0
        return pair_value(CROSS_D_MARKER, size)
    return pattern_value(lba, size)


@dataclass
class VersionFile:
    slot: int
    stripe: int
    epoch: int
    token: str
    path: Path
    size: int


@dataclass
class MediaScan:
    media_root: Path
    lanes: dict[int, Path]
    files: dict[tuple[int, int], list[VersionFile]]

    def all_stripe_files(self, stripe: int) -> list[VersionFile]:
        return [vf for (slot, s), versions in self.files.items() if s == stripe for vf in versions]


def scan_media(root: Path) -> MediaScan:
    """直接枚举成员目录中的全部片段文件（含历史版本），不经过 loom.Media。"""
    media_root = Path(root) / "member-media"
    lanes: dict[int, Path] = {}
    files: dict[tuple[int, int], list[VersionFile]] = {}
    if media_root.is_dir():
        for lane in sorted(media_root.glob("member-*")):
            match = _LANE_RE.fullmatch(lane.name)
            if not match or not lane.is_dir():
                continue
            slot = int(match.group(1))
            lanes[slot] = lane
            for candidate in sorted(lane.rglob("*.blk")):
                if not candidate.is_file():
                    continue
                relative = candidate.relative_to(lane).as_posix()
                fragment = _FRAGMENT_RE.fullmatch(relative)
                if fragment is None:
                    continue
                epoch_text, stripe_text, token = fragment.groups()
                version = VersionFile(
                    slot=slot,
                    stripe=int(stripe_text),
                    epoch=int(epoch_text),
                    token=token,
                    path=candidate,
                    size=candidate.stat().st_size,
                )
                files.setdefault((slot, version.stripe), []).append(version)
    return MediaScan(media_root, lanes, files)


@dataclass
class CatalogInfo:
    exists: bool
    revision: int | None
    members: list[dict[str, Any]]
    stripes: dict[int, dict[str, Any]]
    geometry: Spec | None


def read_catalog(root: Path) -> CatalogInfo:
    """以只读方式直接读取 loom.sqlite3（目录是契约指定的当前指针权威）。

    这里独立写 SQL，不导入 loom.catalog，也不调用 Array；仅把目录内容当作
    “当前版本 token / 摘要”的交叉引用，布局期望仍全部来自契约公式与自选输入。
    """
    database = Path(root) / "loom.sqlite3"
    if not database.is_file():
        return CatalogInfo(False, None, [], {}, None)
    uri = database.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        header = connection.execute("SELECT * FROM header WHERE id = 1").fetchone()
        geometry = Spec(header["member_count"], header["stripe_count"], header["block_bytes"])
        members = [
            dict(slot=row["slot"], epoch=row["epoch"], state=row["state"])
            for row in connection.execute("SELECT slot, epoch, state FROM members ORDER BY slot")
        ]
        stripes: dict[int, dict[str, Any]] = {}
        for row in connection.execute("SELECT stripe, token, revision, digests FROM stripes"):
            digests = json.loads(row["digests"])
            stripes[int(row["stripe"])] = dict(
                token=row["token"],
                revision=row["revision"],
                digests={slot: digest for slot, digest in enumerate(digests)},
            )
        return CatalogInfo(True, header["revision"], members, stripes, geometry)
    finally:
        connection.close()


def current_fragment(scan: MediaScan, catalog: CatalogInfo, stripe: int, slot: int) -> VersionFile | None:
    """按目录中的当前 token 在物理扫描结果里定位当前片段文件（路径由扫描得到）。"""
    record = catalog.stripes.get(stripe)
    if record is None:
        return None
    token = record["token"]
    for version in scan.files.get((slot, stripe), []):
        if version.token == token:
            return version
    return None


def relative_file(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


def _read_fragment(path: Path, size: int) -> tuple[str | None, bytes | None, str]:
    """返回 (state, bytes, hex)；state ∈ ok/missing/bad_length/io_error。"""
    try:
        payload = path.read_bytes()
    except FileNotFoundError:
        return "missing", None, None
    except OSError as error:  # pragma: no cover - 防御
        return "io_error", None, f"read-error:{error}"
    if len(payload) != size:
        return "bad_length", payload, payload.hex()
    return "ok", payload, payload.hex()


def audit_stripe(
    spec: Spec,
    root: Path,
    scan: MediaScan,
    catalog: CatalogInfo,
    stripe: int,
    expected: dict[int, bytes],
) -> dict[str, Any]:
    """对一条已发布条带做三方核对：逻辑期望 ↔ 成员文件字节 ↔ 校验结果。

    ``expected`` 必须覆盖该条带全部数据 LBA（未在请求中显式写入的槽位按契约
    组装规则期望为全零，由调用方负责补全）。
    """
    size = spec.block_bytes
    parity_slot = spec.parity_member(stripe)
    data_slots = spec.data_members(stripe)
    record = catalog.stripes.get(stripe)
    findings: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []

    if record is None:
        findings.append(dict(rule_id="R3_PUBLISH", severity="error",
                             code="catalog_stripe_missing", stripe=stripe,
                             message=f"目录中没有条带 {stripe} 的当前指针"))
        return dict(stripe=stripe, published=False, contract_parity=parity_slot,
                    contract_data=list(data_slots), positions=positions,
                    parity=None, findings=findings, transposition=None)

    # 1) 数据槽：逻辑地址期望 vs 契约成员文件实际字节。
    observed_data: dict[int, bytes] = {}
    for offset, member in enumerate(data_slots):
        lba = stripe * spec.width + offset
        wanted = expected[lba]
        version = current_fragment(scan, catalog, stripe, member)
        if version is None:
            state, payload, hexed = "missing", None, None
            file_rel = f"member-media/member-{member:02d}/epoch-*/{stripe:05d}-{record['token']}.blk"
        else:
            state, payload, hexed = _read_fragment(version.path, size)
            file_rel = relative_file(root, version.path)
        catalog_digest = record["digests"].get(member)
        digest_ok = bool(payload is not None and len(payload) == size
                         and sha256_hex(payload) == catalog_digest)
        if state == "ok" and payload == wanted:
            health = "ok"
        elif state == "missing":
            health = "missing"
        elif state == "bad_length":
            health = "bad_length"
        else:
            health = "byte_mismatch"
        if health != "ok":
            findings.append(dict(
                rule_id="R1_PLACEMENT" if health == "byte_mismatch" else "R3_PUBLISH",
                severity="error", code=f"position_{health}", stripe=stripe, lba=lba,
                member=member, offset=offset, file=file_rel,
                expected_hex=wanted.hex(), actual_hex=hexed,
                catalog_digest_ok=digest_ok,
                message=(f"LBA {lba} 契约应落在 member-{member:02d}（条带 {stripe} 偏移 {offset}），"
                         f"但文件字节状态为 {health}"),
            ))
        positions.append(dict(
            lba=lba, stripe=stripe, offset=offset, member=member, role="data",
            file=file_rel, state=state, health=health, catalog_digest_ok=digest_ok,
            expected_hex=wanted.hex(), actual_hex=hexed,
        ))
        if payload is not None and len(payload) == size:
            observed_data[member] = payload

    # 2) 校验槽：文件字节 vs 独立 XOR；以及“按自选输入应有的校验” vs 实际校验文件。
    parity_version = current_fragment(scan, catalog, stripe, parity_slot)
    parity_file: dict[str, Any]
    if parity_version is None:
        parity_file = dict(member=parity_slot, file=None, state="missing",
                           parity_file_hex=None, xor_observed_hex=None, equation_ok=False)
        findings.append(dict(rule_id="R3_PUBLISH", severity="error", code="parity_file_missing",
                             stripe=stripe, member=parity_slot,
                             message=f"校验成员 member-{parity_slot:02d} 缺少条带 {stripe} 当前文件"))
    else:
        p_state, p_payload, p_hex = _read_fragment(parity_version.path, size)
        parity_rel = relative_file(root, parity_version.path)
        xor_observed: str | None = None
        equation_ok = False
        if p_state == "ok" and len(observed_data) == len(data_slots):
            xor_bytes_observed = xor_bytes([observed_data[m] for m in data_slots], size)
            xor_observed = xor_bytes_observed.hex()
            equation_ok = xor_observed == p_hex
            if not equation_ok:
                findings.append(dict(
                    rule_id="R2_PARITY_EQUATION", severity="error", code="parity_equation_mismatch",
                    stripe=stripe, parity_member=parity_slot, file=parity_rel,
                    parity_file_hex=p_hex, xor_of_data_files_hex=xor_observed,
                    message=(f"条带 {stripe} 指定校验槽 member-{parity_slot:02d} 的字节不等于"
                             f"数据槽文件 XOR（方程不成立）"),
                ))
        wanted_parity = xor_bytes([expected[stripe * spec.width + k] for k in range(spec.width)], size)
        oracle_match = p_state == "ok" and p_payload == wanted_parity
        if not oracle_match and p_state == "ok":
            findings.append(dict(
                rule_id="R2_PARITY_EQUATION", severity="error", code="parity_value_mismatch",
                stripe=stripe, parity_member=parity_slot, file=parity_rel,
                expected_parity_hex=wanted_parity.hex(), parity_file_hex=p_hex,
                message="校验文件内容与按自选输入独立计算的期望校验不一致",
            ))
        parity_file = dict(
            member=parity_slot, role="parity", file=parity_rel, state=p_state,
            catalog_digest_ok=(p_payload is not None and len(p_payload) == size
                               and sha256_hex(p_payload) == record["digests"].get(parity_slot)),
            parity_file_hex=p_hex,
            expected_parity_hex=wanted_parity.hex(),
            xor_observed_hex=xor_observed,
            equation_ok=equation_ok,
            oracle_parity_match_file=oracle_match,
        )
        positions.append(dict(
            lba=None, stripe=stripe, offset=None, member=parity_slot, role="parity",
            file=parity_rel, state=p_state, health="ok" if oracle_match else "mismatch",
            catalog_digest_ok=parity_file["catalog_digest_ok"],
            expected_hex=wanted_parity.hex(), actual_hex=p_hex,
        ))

    # 3) 相邻数据槽对调诊断（字节交叉互换的确定性签名）。
    transposition = diagnose_transposition(spec, stripe, data_slots, positions, expected)
    if transposition is not None:
        findings.append(dict(
            rule_id="R1_PLACEMENT", severity="critical", code="adjacent_data_slot_transposition",
            stripe=stripe, detail=transposition,
            message=(f"条带 {stripe} 相邻数据槽 {transposition['slot_a']} / {transposition['slot_b']} "
                     f"的字节发生对调：LBA {transposition['lba_a']} 的值出现在 member-"
                     f"{transposition['slot_b']:02d}，反之亦然；普通读写共用映射时读回仍会全对")))

    return dict(
        stripe=stripe, published=True, token=record["token"],
        catalog_revision=record["revision"],
        contract_parity=parity_slot, contract_data=list(data_slots),
        positions=positions, parity=parity_file, findings=findings,
        transposition=transposition,
    )


def diagnose_transposition(
    spec: Spec,
    stripe: int,
    data_slots: tuple[int, ...],
    positions: list[dict[str, Any]],
    expected: dict[int, bytes],
) -> dict[str, Any] | None:
    """检测相邻两个数据槽的字节交叉对调（映射变异或物理换槽的共同签名）。"""
    by_member = {position["member"]: position for position in positions if position["role"] == "data"}
    for k in range(len(data_slots) - 1):
        slot_a = data_slots[k]
        slot_b = data_slots[k + 1]
        lba_a = stripe * spec.width + k
        lba_b = stripe * spec.width + k + 1
        pa = by_member.get(slot_a)
        pb = by_member.get(slot_b)
        if pa is None or pb is None or pa["actual_hex"] is None or pb["actual_hex"] is None:
            continue
        ea = expected[lba_a].hex()
        eb = expected[lba_b].hex()
        if pa["actual_hex"] == eb and pb["actual_hex"] == ea and ea != eb:
            return dict(
                kind="adjacent_data_slot_transposition", stripe=stripe,
                offset_a=k, offset_b=k + 1,
                lba_a=lba_a, lba_b=lba_b, slot_a=slot_a, slot_b=slot_b,
                value_a_hex=ea, value_b_hex=eb,
                file_a=pa["file"], file_b=pb["file"],
            )
    return None


def check_implicit_stripe(
    spec: Spec, root: Path, scan: MediaScan, catalog: CatalogInfo, stripe: int
) -> dict[str, Any]:
    """核对从未发布的条带：目录无指针、物理目录无该条带任何文件。"""
    lba = stripe * spec.width
    record = catalog.stripes.get(stripe)
    physical = [
        dict(member=version.slot, epoch=version.epoch, token=version.token,
             file=relative_file(root, version.path), size=version.size)
        for version in scan.all_stripe_files(stripe)
    ]
    ok = record is None and not physical
    return dict(stripe=stripe, lba=lba, catalog_published=record is not None,
               physical_fragments=physical, ok=ok,
               expectation="目录无当前指针且成员目录无此条带文件 -> 逻辑读隐式零")


def independent_rebuild(
    spec: Spec,
    root: Path,
    scan: MediaScan,
    catalog: CatalogInfo,
    stripe: int,
    target_slot: int,
) -> dict[str, Any]:
    """用原始文件中除目标槽外的全部片段独立 XOR 重建（对照 loom Decoder）。

    同时逐槽对照自选期望，给出“重建是否可信”的独立判断——不调用 loom.decode。
    """
    size = spec.block_bytes
    record = catalog.stripes.get(stripe)
    parts: dict[int, bytes] = {}
    states: dict[int, str] = {}
    digest_ok: dict[int, bool] = {}
    for slot in range(spec.members):
        version = current_fragment(scan, catalog, stripe, slot)
        if version is None:
            states[slot] = "missing"
            digest_ok[slot] = False
            continue
        state, payload, _ = _read_fragment(version.path, size)
        states[slot] = state
        if payload is not None and len(payload) == size:
            parts[slot] = payload
            expected_digest = record["digests"].get(slot) if record else None
            digest_ok[slot] = expected_digest is None or sha256_hex(payload) == expected_digest
            # 等长但内容被改写的文件长度检查通过，必须再用目录摘要识别为 bad_digest。
            if state == "ok" and not digest_ok[slot]:
                states[slot] = "bad_digest"
        else:
            digest_ok[slot] = False
    partner_slots = [slot for slot in range(spec.members) if slot != target_slot]
    complete = all(states[slot] == "ok" and digest_ok[slot] for slot in partner_slots)
    others = [parts[slot] for slot in partner_slots if slot in parts]
    rebuilt = xor_bytes(others, size) if complete and len(others) == spec.members - 1 else None
    return dict(stripe=stripe, target_member=target_slot,
                partner_states={str(slot): states[slot] for slot in partner_slots},
                partner_digest_ok={str(slot): digest_ok[slot] for slot in partner_slots},
                all_partners_readable=complete,
                rebuilt_hex=rebuilt.hex() if rebuilt is not None else None)
