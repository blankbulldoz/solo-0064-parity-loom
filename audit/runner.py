"""核对场景编排：在临时阵列上运行真实 loom 数据通路，并用 contract 预言机独立取证。

每个场景使用独立临时阵列根目录（默认保留在本次运行的 ``arrays/`` 下，便于值班
人员直接 hexdump 定位）。所有“期望”来自 :mod:`audit.contract` 的契约公式与本套件
自选的确定性输入；loom 仅作为被验证系统（``loom.service.Array``，与 HTTP 共用入口）。
"""

from __future__ import annotations

import contextlib
import os
import platform
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import contract as C
from .report import write_outputs

REPO_ROOT = Path(__file__).resolve().parent.parent

# 两种成员数；大块大小也不同，顺便验证预言机对块长的独立性。
GEOMETRIES: list[dict[str, int]] = [
    dict(members=4, stripes=10, block_bytes=16, written_stripes=8),
    dict(members=5, stripes=12, block_bytes=32, written_stripes=10),
]
FAULT_STRIPES = 4  # 故障/对调场景使用的条带数（只需条带 0、1）


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #


def make_array(root: Path, spec: C.Spec):
    """创建（或打开）一个真实栅衡阵列；延迟导入 loom，保证 oracle 模块本身无依赖。"""
    from loom.geometry import Geometry
    from loom.service import Array

    root.mkdir(parents=True, exist_ok=True)
    return Array(root, Geometry(spec.members, spec.stripes, spec.block_bytes))


def loom_error(exc: BaseException) -> dict[str, Any]:
    return dict(
        type=type(exc).__name__,
        status=getattr(exc, "status", None),
        code=getattr(exc, "code", None),
        message=str(exc),
        details=dict(getattr(exc, "details", {}) or {}),
    )


def loom_read(array: Any, start: int, count: int) -> dict[str, Any]:
    try:
        return dict(ok=True, result=array.read(start, count), error=None)
    except Exception as exc:  # noqa: BLE001 - 故障读取规则本身就是被观测对象
        return dict(ok=False, result=None, error=loom_error(exc))


def loom_probe(array: Any, stripe: int) -> dict[str, Any]:
    try:
        return dict(ok=True, result=array.probe(stripe), error=None)
    except Exception as exc:  # noqa: BLE001
        return dict(ok=False, result=None, error=loom_error(exc))


def check(check_id: str, rule_id: str, title: str, ok: bool, **evidence: Any) -> dict[str, Any]:
    return dict(id=check_id, rule=rule_id, title=title, ok=bool(ok), evidence=evidence)


def scenario_dict(
    sid: str,
    title: str,
    spec: C.Spec,
    root: Path,
    checks: list[dict[str, Any]],
    *,
    observations: dict[str, Any] | None = None,
    pair_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return dict(
        id=sid,
        title=title,
        ok=all(item["ok"] for item in checks),
        geometry=dict(members=spec.members, stripes=spec.stripes,
                      block_bytes=spec.block_bytes, width=spec.width),
        root=str(root),
        checks=checks,
        observations=observations or {},
        pair_rows=pair_rows or [],
    )


def corrupt_same_length(path: Path, marker: int) -> tuple[bytes, bytes]:
    """把成员文件原地改写为等长垃圾字节（模拟内容损坏，保留长度以命中 bad_digest）。"""
    before = path.read_bytes()
    path.write_bytes(bytes([marker & 0xFF]) * len(before))
    return before, path.read_bytes()


def swap_file_bytes(path_a: Path, path_b: Path) -> tuple[bytes, bytes, bytes, bytes]:
    """交换两个当前片段文件的字节（模拟物理相邻槽对调）。"""
    before_a, before_b = path_a.read_bytes(), path_b.read_bytes()
    path_a.write_bytes(before_b)
    path_b.write_bytes(before_a)
    return before_a, before_b, path_a.read_bytes(), path_b.read_bytes()


@contextlib.contextmanager
def swapped_adjacent_mapping():
    """变异：把条带 0 的前两个“数据槽成员”在映射中对调。

    同时修补 writepath/readpath 已绑定的 ``locate`` 名字（它们以
    ``from .layout import locate`` 导入），使真实读写通路使用被对调的同一套映射；
    审计预言机始终使用自己的契约公式，不受补丁影响。
    """
    from dataclasses import replace

    import loom.readpath as readpath
    import loom.writepath as writepath
    from loom.layout import locate as original_locate

    def swapped(geometry: Any, stripe: int) -> Any:
        layout = original_locate(geometry, stripe)
        if stripe == 0 and len(layout.data) >= 2:
            data = (layout.data[1], layout.data[0], *layout.data[2:])
            return replace(layout, data=data)
        return layout

    original_write = writepath.locate
    original_read = readpath.locate
    writepath.locate = swapped
    readpath.locate = swapped
    try:
        yield swapped
    finally:
        writepath.locate = original_write
        readpath.locate = original_read


def seed_fault_array(spec: C.Spec, root: Path) -> tuple[Any, list[bytes], Any]:
    """播种条带 0、1 的完整确定性载荷（含选定对 AA/55 与完好槽 C3、跨条带 D4）。"""
    array = make_array(root, spec)
    width = spec.width
    size = spec.block_bytes
    payloads = [C.fault_seed_value(lba, size, width) for lba in range(2 * width)]
    receipt = array.write(0, payloads, None)
    return array, payloads, receipt


def position_of(audit: dict[str, Any], lba: int) -> dict[str, Any] | None:
    return next((item for item in audit["positions"] if item.get("lba") == lba), None)


# --------------------------------------------------------------------------- #
# 场景 1：两种成员数上的完整轮换 + 全量物理核对 + 真实零/隐式零 + 正对照读回
# --------------------------------------------------------------------------- #


def scenario_rotation(big: dict[str, int], root: Path) -> dict[str, Any]:
    spec = C.Spec(big["members"], big["stripes"], big["block_bytes"])
    written = big["written_stripes"]
    width = spec.width
    size = spec.block_bytes
    zero_lbas = (2, (written - 1) * width + 1)

    array = make_array(root, spec)
    payloads = [C.rotation_value(lba, size, zero_lbas) for lba in range(written * width)]
    receipt = array.write(0, payloads, None)

    catalog = C.read_catalog(root)
    scan = C.scan_media(root)

    rotation_map: list[dict[str, Any]] = []
    audits: dict[int, dict[str, Any]] = {}
    implicit_evidence: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []

    for stripe in range(spec.stripes):
        parity_slot = spec.parity_member(stripe)
        data_slots = spec.data_members(stripe)
        if stripe < written:
            expected = {lba: payloads[lba] for lba in spec.stripe_lbas(stripe)}
            audit = C.audit_stripe(spec, root, scan, catalog, stripe, expected)
            audits[stripe] = audit
            all_findings.extend(audit["findings"])
            rotation_map.append(dict(
                stripe=stripe, parity_member=parity_slot,
                data_slots=[dict(member=member, lba=stripe * width + offset)
                            for offset, member in enumerate(data_slots)],
                equation_ok=bool(audit["parity"] and audit["parity"]["equation_ok"]),
                findings=len(audit["findings"]),
            ))
        else:
            implicit = C.check_implicit_stripe(spec, root, scan, catalog, stripe)
            read = loom_read(array, stripe * width, 1)
            block = read["result"]["blocks"][0] if read["ok"] else None
            implicit_evidence.append(dict(
                **implicit,
                loom_source=block["source"] if block else None,
                loom_hex=block["hex"] if block else (read["error"] if not read["ok"] else None),
                loom_version=block["version"] if block else None,
                loom_ok=read["ok"],
            ))

    # 正确映射下的全量写后读正对照（独立于后续变异实验）。
    full_read = loom_read(array, 0, written * width)
    roundtrip_rows = []
    roundtrip_ok = False
    if full_read["ok"]:
        blocks = sorted(full_read["result"]["blocks"], key=lambda item: item["lba"])
        roundtrip_rows = [dict(lba=item["lba"], source=item["source"],
                               hex_match=item["hex"] == payloads[item["lba"]].hex())
                          for item in blocks]
        roundtrip_ok = len(blocks) == written * width and all(row["hex_match"] for row in roundtrip_rows)

    # 显式真实零块：写入全零载荷后，文件字节必须是零且摘要可核对，读回 direct 零。
    zero_evidence = []
    zero_checks_ok = True
    for lba in zero_lbas:
        stripe, offset = spec.locate_lba(lba)
        member = spec.lba_member(lba)
        position = position_of(audits[stripe], lba)
        read = loom_read(array, lba, 1)
        block = read["result"]["blocks"][0] if read["ok"] else None
        file_zero = bool(position and position["actual_hex"] == "00" * size
                          and position["catalog_digest_ok"])
        read_zero = bool(block and block["hex"] == "00" * size and block["source"] == "direct")
        zero_evidence.append(dict(
            lba=lba, stripe=stripe, offset=offset, member=member,
            file=position["file"] if position else None,
            file_hex=position["actual_hex"] if position else None,
            catalog_digest_ok=position["catalog_digest_ok"] if position else False,
            loom_source=block["source"] if block else None,
            loom_hex=block["hex"] if block else None,
            real_zero_file=file_zero, real_zero_read=read_zero,
        ))
        zero_checks_ok = zero_checks_ok and file_zero and read_zero

    # 已发布区最后一块 -> 第一个隐式零块的同请求跨界读。
    boundary_lba = written * width - 1
    mixed = loom_read(array, boundary_lba, 2)
    mixed_evidence = None
    mixed_ok = False
    if mixed["ok"]:
        mixed_blocks = mixed["result"]["blocks"]
        mixed_evidence = [dict(lba=item["lba"], source=item["source"], hex=item["hex"],
                               expected_hex=payloads[item["lba"]].hex()
                               if item["lba"] < written * width else "00" * size)
                          for item in mixed_blocks]
        mixed_ok = (
            mixed_blocks[0]["lba"] == boundary_lba
            and mixed_blocks[0]["source"] == "direct"
            and mixed_blocks[0]["hex"] == payloads[boundary_lba].hex()
            and mixed_blocks[1]["lba"] == written * width
            and mixed_blocks[1]["source"] == "implicit"
            and mixed_blocks[1]["hex"] == "00" * size
            and mixed_blocks[1]["version"] is None
        )

    covered_parity = sorted({spec.parity_member(s) for s in range(spec.members)})
    receipt_versions = set(receipt["detail"]["versions"].keys())
    expected_versions = {str(s) for s in range(written)}

    checks = [
        check("rot-receipt-covers-stripes", "R3_PUBLISH",
              "一笔全量写入的回执为每个已写条带发布版本",
              receipt_versions == expected_versions,
              receipt_revision=receipt["revision"], versions=sorted(receipt_versions)),
        check("rot-complete-parity-rotation", "R1_PLACEMENT",
              f"前 {spec.members} 个条带覆盖校验槽 0..{spec.members - 1} 的完整轮换",
              covered_parity == list(range(spec.members)),
              parity_sequence=[spec.parity_member(s) for s in range(written)],
              covered=covered_parity),
        check("rot-catalog-geometry", "R3_PUBLISH",
              "只读目录中的几何与本次契约几何一致",
              catalog.exists and catalog.geometry is not None
              and (catalog.geometry.members, catalog.geometry.stripes,
                   catalog.geometry.block_bytes) == (spec.members, spec.stripes, spec.block_bytes),
              catalog_geometry=None if catalog.geometry is None else
              dict(members=catalog.geometry.members, stripes=catalog.geometry.stripes,
                   block_bytes=catalog.geometry.block_bytes)),
        check("rot-all-positions-match-contract-bytes", "R1_PLACEMENT",
              "每个逻辑 LBA 的期望字节都出现在契约成员当前文件中",
              not all_findings and all(
                  position["health"] == "ok"
                  for audit in audits.values() for position in audit["positions"]
                  if position["role"] == "data"),
              positions_checked=sum(1 for a in audits.values()
                                    for p in a["positions"] if p["role"] == "data"),
              findings=all_findings[:20]),
        check("rot-all-parity-equations-hold", "R2_PARITY_EQUATION",
              "每条已发布条带指定校验槽的 XOR 方程与期望校验均成立",
              all(audit["parity"] and audit["parity"]["equation_ok"]
                  and audit["parity"]["oracle_parity_match_file"] for audit in audits.values()),
              stripes=len(audits)),
        check("rot-positive-readback", "R5_DIRECT_READ",
              "正确映射下全量写后读逐块等于自选输入（正对照）",
              roundtrip_ok, blocks=len(roundtrip_rows),
              mismatches=[row for row in roundtrip_rows if not row["hex_match"]][:10]),
        check("rot-explicit-real-zero-blocks", "R3_PUBLISH",
              "显式写入的全零块在成员文件中是真实零字节且摘要有效、读回 direct 零",
              zero_checks_ok, zero_blocks=zero_evidence),
        check("rot-never-published-implicit-zero", "R4_IMPLICIT_ZERO",
              "从未写入的条带无目录指针、无物理文件，逻辑读为 implicit 零",
              all(item["ok"] and item["loom_ok"] and item["loom_source"] == "implicit"
                  and item["loom_hex"] == "00" * size for item in implicit_evidence),
              stripes=implicit_evidence),
        check("rot-published-to-implicit-boundary", "R4_IMPLICIT_ZERO",
              "同一读请求跨越已发布末块与未发布首块时来源分别为 direct/implicit",
              mixed_ok, blocks=mixed_evidence),
    ]

    return scenario_dict(
        f"rotation-{spec.members}",
        f"成员数 {spec.members}：完整校验轮换 / 全量物理布局 / 真实零与隐式零",
        spec, root, checks,
        observations=dict(rotation_map=rotation_map, zero_blocks=zero_evidence,
                           implicit=implicit_evidence, mixed_boundary=mixed_evidence,
                           roundtrip=roundtrip_rows),
    )


# --------------------------------------------------------------------------- #
# 场景 2：单笔写入跨越条带边界
# --------------------------------------------------------------------------- #


def scenario_boundary(spec: C.Spec, root: Path) -> dict[str, Any]:
    array = make_array(root, spec)
    width = spec.width
    size = spec.block_bytes
    start = width - 1  # 条带 0 的最后一个数据偏移
    values = [bytes([0x10]) * size, bytes([0x11]) * size, bytes([0x12]) * size]

    receipt = array.write(start, values, None)
    read = loom_read(array, start, 3)

    catalog = C.read_catalog(root)
    scan = C.scan_media(root)
    explicit = {width - 1: values[0], width: values[1], width + 1: values[2]}

    audits = {}
    crossing = []
    for stripe in (0, 1):
        expected = {lba: explicit.get(lba, bytes(size)) for lba in spec.stripe_lbas(stripe)}
        audit = C.audit_stripe(spec, root, scan, catalog, stripe, expected)
        audits[stripe] = audit
        for position in audit["positions"]:
            if position["role"] != "data":
                continue
            lba = position["lba"]
            crossing.append(dict(
                lba=lba, stripe=stripe, offset=position["offset"], member=position["member"],
                requested=lba in explicit,
                expected_hex=position["expected_hex"], actual_hex=position["actual_hex"],
                byte_match=position["health"] == "ok", file=position["file"],
            ))

    read_blocks = read["result"]["blocks"] if read["ok"] else []
    readback_ok = (
        read["ok"]
        and [block["hex"] for block in read_blocks] == [value.hex() for value in values]
        and all(block["source"] == "direct" for block in read_blocks)
    )
    receipt_two = set(receipt["detail"]["versions"]) == {"0", "1"}
    no_findings = all(not audit["findings"] for audit in audits.values())
    parity_ok = all(audit["parity"]["equation_ok"] and audit["parity"]["oracle_parity_match_file"]
                    for audit in audits.values())
    crossing_ok = all(row["byte_match"] for row in crossing if row["requested"])

    # 条带 0 中请求未覆盖的 offset 0 由组装规则补零并随完整条带发布为真实文件。
    assembled_zero = position_of(audits[0], 0)
    assembled_zero_ok = bool(assembled_zero and assembled_zero["actual_hex"] == "00" * size
                             and assembled_zero["catalog_digest_ok"])

    checks = [
        check("bnd-receipt-crosses-two-stripes", "R3_PUBLISH",
              "跨边界单笔写入的回执版本恰好覆盖条带 0 与条带 1",
              receipt_two, versions=sorted(receipt["detail"]["versions"])),
        check("bnd-readback", "R5_DIRECT_READ",
              "跨边界三个逻辑块写后读与输入一致且均为 direct",
              readback_ok, read=[dict(lba=b["lba"], source=b["source"], hex=b["hex"])
                                 for b in read_blocks],
              error=read["error"]),
        check("bnd-contract-placement", "R1_PLACEMENT",
              "三个跨边界块按契约分别落到各自条带的成员文件且字节一致",
              crossing_ok, crossing=crossing),
        check("bnd-parity", "R2_PARITY_EQUATION",
              "两条涉及条带的独立 XOR 校验全部成立",
              parity_ok,
              parity=[dict(stripe=s, parity_member=a["contract_parity"],
                           file=a["parity"]["file"], equation_ok=a["parity"]["equation_ok"],
                           oracle_match=a["parity"]["oracle_parity_match_file"])
                      for s, a in audits.items()]),
        check("bnd-assembled-slots-published-as-real-zero", "R3_PUBLISH",
              "写入未覆盖的同条带槽位按组装补零并发布为真实零字节文件",
              assembled_zero_ok,
              lba=0, member=spec.lba_member(0),
              file=assembled_zero["file"] if assembled_zero else None,
              actual_hex=assembled_zero["actual_hex"] if assembled_zero else None,
              catalog_digest_ok=assembled_zero["catalog_digest_ok"] if assembled_zero else False),
        check("bnd-no-physical-findings", "R1_PLACEMENT",
              "独立物理核对对两条带无任何发现",
              no_findings,
              findings=[f for a in audits.values() for f in a["findings"]]),
    ]
    return scenario_dict(
        f"boundary-{spec.members}",
        f"成员数 {spec.members}：单笔写入跨越条带边界（LBA {width - 1}..{width + 1}）",
        spec, root, checks, observations=dict(crossing=crossing),
    )


# --------------------------------------------------------------------------- #
# 场景 3：同一条带单片失效 —— 命中坏槽 vs 仅与坏槽同条带
# --------------------------------------------------------------------------- #


def scenario_fault_single(spec: C.Spec, root: Path, pair_rows: list[dict[str, Any]]) -> dict[str, Any]:
    array, payloads, _receipt = seed_fault_array(spec, root)
    size = spec.block_bytes
    pair = spec.pair()
    member_a = pair["member_a"]
    member_b = pair["member_b"]

    catalog_before = C.read_catalog(root)
    scan_before = C.scan_media(root)
    vf_a = C.current_fragment(scan_before, catalog_before, 0, member_a)
    vf_b = C.current_fragment(scan_before, catalog_before, 0, member_b)
    pre_a = vf_a.path.read_bytes() if vf_a else b""
    pre_b = vf_b.path.read_bytes() if vf_b else b""
    seed_pair_ok = pre_a == payloads[0] and pre_b == payloads[1]

    before_hex, after_a = corrupt_same_length(vf_a.path, C.FAULT_MARKER_1)

    catalog = C.read_catalog(root)
    scan = C.scan_media(root)
    audit = C.audit_stripe(spec, root, scan, catalog, 0,
                           {lba: payloads[lba] for lba in spec.stripe_lbas(0)})
    rebuild = C.independent_rebuild(spec, root, scan, catalog, 0, member_a)

    read_pair = loom_read(array, 0, 2)
    read_a = loom_read(array, 0, 1)
    read_b = loom_read(array, 1, 1)
    probe = loom_probe(array, 0)

    pos_a = position_of(audit, 0)
    pos_b = position_of(audit, 1)
    block_a = read_a["result"]["blocks"][0] if read_a["ok"] else None
    block_b = read_b["result"]["blocks"][0] if read_b["ok"] else None
    pair_blocks = read_pair["result"]["blocks"] if read_pair["ok"] else []

    loom_hit_rebuilt = bool(read_a["ok"] and block_a["source"] == "reconstructed"
                            and block_a["hex"] == pair["value_a_hex"])
    loom_neighbor_direct = bool(read_b["ok"] and block_b["source"] == "direct"
                                and block_b["hex"] == pair["value_b_hex"])
    combined_sources = [block["source"] for block in pair_blocks]
    probe_result = probe["result"] if probe["ok"] else None

    pair_rows.extend([
        dict(geometry=f"N={spec.members},B={size}", case="F1 同条带单片失效",
             request="读 LBA 0（选定对 A）", lba=0, stripe=0, contract_member=member_a,
             target_slot_bad=True, bad_slots_in_stripe=[member_a],
             loom_outcome=block_a["source"] if block_a else f"ERROR:{read_a['error']['code']}",
             bytes_match=bool(block_a and block_a["hex"] == pair["value_a_hex"]),
             rule="R6_SINGLE_REBUILD"),
        dict(geometry=f"N={spec.members},B={size}", case="F1 同条带单片失效",
             request="读 LBA 1（选定对 B，相邻槽）", lba=1, stripe=0, contract_member=member_b,
             target_slot_bad=False, bad_slots_in_stripe=[member_a],
             loom_outcome=block_b["source"] if block_b else f"ERROR:{read_b['error']['code']}",
             bytes_match=bool(block_b and block_b["hex"] == pair["value_b_hex"]),
             rule="R5_DIRECT_READ"),
    ])

    checks = [
        check("f1-seed-pair-placement", "R1_PLACEMENT",
              "故障注入前，选定对 AA/55 已在契约成员 1/2 文件中（真实写后物理定位）",
              seed_pair_ok, member_a=member_a, member_b=member_b,
              file_a=C.relative_file(root, vf_a.path) if vf_a else None,
              file_b=C.relative_file(root, vf_b.path) if vf_b else None,
              before_a_hex=before_hex.hex(), before_b_hex=pre_b.hex()),
        check("f1-audit-localizes-bad-slot", "R1_PLACEMENT",
              "独立物理核对把损坏定位到条带 0 / member-01 / LBA 0 文件字节",
              bool(pos_a and pos_a["health"] == "byte_mismatch"
                   and pos_a["actual_hex"] == (bytes([C.FAULT_MARKER_1]) * size).hex()),
              position=pos_a, injected_after_hex=after_a.hex()),
        check("f1-adjacent-slot-still-correct", "R1_PLACEMENT",
              "相邻选定对 B 槽（member-02 / LBA 1）文件字节仍为 55",
              bool(pos_b and pos_b["health"] == "ok" and pos_b["actual_hex"] == pair["value_b_hex"]),
              position=pos_b),
        check("f1-parity-equation-flags-corruption", "R2_PARITY_EQUATION",
              "用磁盘实际字节计算的 XOR 与校验文件不一致，而发布校验本身等于独立期望",
              audit["parity"]["equation_ok"] is False
              and audit["parity"]["oracle_parity_match_file"] is True,
              parity=audit["parity"]),
        check("f1-independent-xor-rebuild", "R6_SINGLE_REBUILD",
              "预言机仅用其余原始片段 XOR 即可复原 A 值，且伙伴全部可读",
              rebuild["all_partners_readable"] and rebuild["rebuilt_hex"] == pair["value_a_hex"],
              rebuild=rebuild),
        check("f1-loom-hits-bad-slot-and-rebuilds", "R6_SINGLE_REBUILD",
              "栅衡读命中坏槽 LBA0：来源 reconstructed 且字节等于 AA",
              loom_hit_rebuilt, read=block_a, error=read_a["error"]),
        check("f1-loom-neighbor-same-stripe-direct", "R5_DIRECT_READ",
              "同一请求批次中的相邻 LBA1 仅与坏槽同条带：来源 direct 且字节等于 55",
              loom_neighbor_direct, read=block_b, error=read_b["error"]),
        check("f1-combined-read-sources", "R6_SINGLE_REBUILD",
              "一次读 LBA0..1 的来源序列为 reconstructed,direct",
              read_pair["ok"] and combined_sources == ["reconstructed", "direct"]
              and [b["hex"] for b in pair_blocks] == [pair["value_a_hex"], pair["value_b_hex"]],
              sources=combined_sources, blocks=pair_blocks, error=read_pair["error"]),
        check("f1-probe-recoverable", "R6_SINGLE_REBUILD",
              "栅衡条带探针报告 state=recoverable、invalid=[1]",
              bool(probe["ok"] and probe_result and probe_result.get("state") == "recoverable"
                   and probe_result.get("invalid") == [member_a]),
              probe=probe_result, error=probe["error"]),
    ]
    return scenario_dict(
        f"fault-single-{spec.members}",
        f"成员数 {spec.members}：条带 0 单片失效（损坏 member-{member_a:02d}）——命中坏槽 vs 同条带相邻槽",
        spec, root, checks,
        observations=dict(pair=pair, injection=dict(stripe=0, member=member_a,
                                                    file=C.relative_file(root, vf_a.path),
                                                    marker=f"0x{C.FAULT_MARKER_1:02x}"),
                          audit=audit, rebuild=rebuild,
                          read_pair=read_pair, probe=probe_result),
        pair_rows=pair_rows[-2:],
    )


# --------------------------------------------------------------------------- #
# 场景 4：同一条带双片失效 —— 完好数据请求 vs 损坏数据请求
# --------------------------------------------------------------------------- #


def scenario_fault_double(spec: C.Spec, root: Path, pair_rows: list[dict[str, Any]]) -> dict[str, Any]:
    array, payloads, _receipt = seed_fault_array(spec, root)
    size = spec.block_bytes
    width = spec.width
    pair = spec.pair()
    member_a, member_b, member_c = pair["member_a"], pair["member_b"], spec.lba_member(2)
    member_d = spec.lba_member(width)  # 条带 1 首块契约成员（两种 N 下均为 0）

    catalog_before = C.read_catalog(root)
    scan_before = C.scan_media(root)
    vf_a = C.current_fragment(scan_before, catalog_before, 0, member_a)
    vf_b = C.current_fragment(scan_before, catalog_before, 0, member_b)
    corrupt_same_length(vf_a.path, C.FAULT_MARKER_1)
    corrupt_same_length(vf_b.path, C.FAULT_MARKER_2)

    catalog = C.read_catalog(root)
    scan = C.scan_media(root)
    audit0 = C.audit_stripe(spec, root, scan, catalog, 0,
                            {lba: payloads[lba] for lba in spec.stripe_lbas(0)})
    rebuild_a = C.independent_rebuild(spec, root, scan, catalog, 0, member_a)

    read_intact_c = loom_read(array, 2, 1)
    read_a = loom_read(array, 0, 1)
    read_b = loom_read(array, 1, 1)
    read_whole_stripe = loom_read(array, 0, width)
    read_stripe1_d = loom_read(array, width, 1)
    probe = loom_probe(array, 0)

    pos_a = position_of(audit0, 0)
    pos_b = position_of(audit0, 1)
    pos_c = position_of(audit0, 2)
    block_c = read_intact_c["result"]["blocks"][0] if read_intact_c["ok"] else None
    err_a = read_a["error"]
    err_b = read_b["error"]
    err_whole = read_whole_stripe["error"]
    block_d = read_stripe1_d["result"]["blocks"][0] if read_stripe1_d["ok"] else None
    probe_result = probe["result"] if probe["ok"] else None

    intact_c_ok = bool(block_c and block_c["source"] == "direct"
                      and block_c["hex"] == payloads[2].hex())
    fail_a_ok = bool(not read_a["ok"] and err_a and err_a["code"] == "unrecoverable"
                     and err_a["details"].get("stripe") == 0
                     and err_a["details"].get("target") == member_a
                     and str(member_b) in err_a["details"].get("unavailable", {})
                     and err_a["details"]["unavailable"][str(member_b)] == "bad_digest")
    fail_b_ok = bool(not read_b["ok"] and err_b and err_b["code"] == "unrecoverable"
                     and err_b["details"].get("target") == member_b
                     and str(member_a) in err_b["details"].get("unavailable", {}))
    whole_fail_ok = bool(not read_whole_stripe["ok"]
                         and err_whole and err_whole["code"] == "unrecoverable")
    stripe1_ok = bool(read_stripe1_d["ok"] and block_d["source"] == "direct"
                       and block_d["hex"] == payloads[width].hex())
    probe_ok = bool(probe["ok"] and probe_result
                    and probe_result.get("state") == "unavailable"
                    and sorted(probe_result.get("invalid", [])) == sorted([member_a, member_b]))

    pair_rows.extend([
        dict(geometry=f"N={spec.members},B={size}", case="F2 同条带双片失效",
             request=f"读 LBA 2（完好数据槽 member-{member_c:02d}）", lba=2, stripe=0,
             contract_member=member_c, target_slot_bad=False,
             bad_slots_in_stripe=[member_a, member_b],
             loom_outcome=block_c["source"] if block_c else f"ERROR:{read_intact_c['error']['code']}",
             bytes_match=bool(block_c and block_c["hex"] == payloads[2].hex()),
             rule="R7_MULTI_FAULT_DIRECT"),
        dict(geometry=f"N={spec.members},B={size}", case="F2 同条带双片失效",
             request=f"读 LBA 0（损坏 A 槽 member-{member_a:02d}）", lba=0, stripe=0,
             contract_member=member_a, target_slot_bad=True,
             bad_slots_in_stripe=[member_a, member_b],
             loom_outcome=f"ERROR:{err_a['code'] if err_a else 'none'}",
             bytes_match=False, rule="R8_UNRECOVERABLE"),
    ])

    checks = [
        check("f2-audit-localizes-two-bad-slots", "R1_PLACEMENT",
              "独立核对定位条带 0 的 member-01/02 两个坏槽，member-03 完好",
              bool(pos_a and pos_a["health"] == "byte_mismatch"
                   and pos_b and pos_b["health"] == "byte_mismatch"
                   and pos_c and pos_c["health"] == "ok"),
              positions=[pos_a, pos_b, pos_c]),
        check("f2-rebuild-not-credible-with-second-bad", "R8_UNRECOVERABLE",
              "预言机独立判断：重建 A 时伙伴 B 不可读，重建不可信",
              rebuild_a["all_partners_readable"] is False
              and rebuild_a["partner_states"].get(str(member_b)) == "bad_digest",
              rebuild=rebuild_a),
        check("f2-request-on-intact-data-direct", "R7_MULTI_FAULT_DIRECT",
              "双片失效时请求落在完好数据 LBA2：direct 且字节为 C3",
              intact_c_ok, read=block_c, error=read_intact_c["error"]),
        check("f2-request-on-corrupt-a-fails-unrecoverable", "R8_UNRECOVERABLE",
              "双片失效时请求落在损坏 A 槽 LBA0：unrecoverable 并定位 stripe/target/unavailable",
              fail_a_ok, error=err_a),
        check("f2-request-on-corrupt-b-fails-unrecoverable", "R8_UNRECOVERABLE",
              "请求落在损坏 B 槽 LBA1 同样 unrecoverable，details 指向 member-02",
              fail_b_ok, error=err_b),
        check("f2-whole-stripe-read-fails", "R8_UNRECOVERABLE",
              "按块迭代的整次条带读在首个不可恢复目标处整体失败",
              whole_fail_ok, error=err_whole),
        check("f2-stripe1-request-still-direct", "R9_CROSS_STRIPE",
              "同阵列条带 1 的请求不受条带 0 双故障影响：direct 且字节为 D4",
              stripe1_ok, read=block_d, error=read_stripe1_d["error"],
              contract_member=member_d),
        check("f2-probe-unavailable", "R8_UNRECOVERABLE",
              "条带探针报告 state=unavailable、invalid=[1,2]",
              probe_ok, probe=probe_result, error=probe["error"]),
    ]
    return scenario_dict(
        f"fault-double-{spec.members}",
        f"成员数 {spec.members}：条带 0 双片失效（member-{member_a:02d} + member-{member_b:02d}）"
        "——完好数据请求成功 / 损坏数据请求失败",
        spec, root, checks,
        observations=dict(injection=dict(stripe=0, members=[member_a, member_b],
                                         markers=[f"0x{C.FAULT_MARKER_1:02x}",
                                                  f"0x{C.FAULT_MARKER_2:02x}"]),
                          audit=audit0, rebuild=rebuild_a,
                          reads=dict(intact_c=read_intact_c, corrupt_a=read_a,
                                     corrupt_b=read_b, whole_stripe=read_whole_stripe,
                                     stripe1_d=read_stripe1_d),
                          probe=probe_result),
        pair_rows=pair_rows[-2:],
    )


# --------------------------------------------------------------------------- #
# 场景 5：跨条带但只坏一片 —— 对照
# --------------------------------------------------------------------------- #


def scenario_cross_stripe(spec: C.Spec, root: Path, pair_rows: list[dict[str, Any]]) -> dict[str, Any]:
    array, payloads, _receipt = seed_fault_array(spec, root)
    size = spec.block_bytes
    width = spec.width
    member_a = spec.pair()["member_a"]
    cross_lba = width  # 条带 1 首块
    cross_member = spec.lba_member(cross_lba)

    catalog_before = C.read_catalog(root)
    scan_before = C.scan_media(root)
    vf_a = C.current_fragment(scan_before, catalog_before, 0, member_a)
    corrupt_same_length(vf_a.path, C.FAULT_MARKER_1)

    catalog = C.read_catalog(root)
    scan = C.scan_media(root)
    audit0 = C.audit_stripe(spec, root, scan, catalog, 0,
                            {lba: payloads[lba] for lba in spec.stripe_lbas(0)})
    audit1 = C.audit_stripe(spec, root, scan, catalog, 1,
                           {lba: payloads[lba] for lba in spec.stripe_lbas(1)})

    read_cross = loom_read(array, cross_lba, 1)
    read_stripe1 = loom_read(array, cross_lba, width)
    read_bad_stripe = loom_read(array, 0, 1)

    block_cross = read_cross["result"]["blocks"][0] if read_cross["ok"] else None
    stripe1_blocks = read_stripe1["result"]["blocks"] if read_stripe1["ok"] else []
    block_bad = read_bad_stripe["result"]["blocks"][0] if read_bad_stripe["ok"] else None

    cross_ok = bool(block_cross and block_cross["source"] == "direct"
                    and block_cross["hex"] == payloads[cross_lba].hex()
                    and block_cross.get("member") == cross_member)
    stripe1_full_ok = (
        read_stripe1["ok"]
        and [b["hex"] for b in sorted(stripe1_blocks, key=lambda b: b["lba"])]
        == [payloads[lba].hex() for lba in spec.stripe_lbas(1)]
        and all(b["source"] == "direct" for b in stripe1_blocks)
    )
    bad_stripe_rebuild_ok = bool(block_bad and block_bad["source"] == "reconstructed"
                                 and block_bad["hex"] == payloads[0].hex())
    fault_set = [(f.get("stripe"), f.get("member"))
                 for audit in (audit0, audit1) for f in audit["findings"]
                 if f["code"] in ("position_byte_mismatch", "position_missing",
                                  "parity_equation_mismatch")]

    pair_rows.append(dict(geometry=f"N={spec.members},B={size}", case="F3 跨条带单片对照",
                           request=f"读条带 1 LBA {cross_lba}（契约 member-{cross_member:02d}）",
                           lba=cross_lba, stripe=1, contract_member=cross_member,
                           target_slot_bad=False, bad_slots_in_stripe=[member_a],
                           bad_stripe=0, loom_outcome=block_cross["source"] if block_cross
                           else f"ERROR:{read_cross['error']['code']}",
                           bytes_match=bool(block_cross and block_cross["hex"] == payloads[cross_lba].hex()),
                           rule="R9_CROSS_STRIPE"))

    checks = [
        check("f3-fault-confined-to-stripe0", "R9_CROSS_STRIPE",
              "物理核对：唯一内容坏片在条带 0/member-01；条带 1 无任何发现",
              any(f["code"] == "position_byte_mismatch" and f.get("member") == member_a
                  for f in audit0["findings"]) and not audit1["findings"],
              fault_findings=audit0["findings"], stripe1_findings=audit1["findings"]),
        check("f3-cross-stripe-request-direct", "R9_CROSS_STRIPE",
              "对条带 1 首块的请求落在完好槽：direct 且字节为 D4（SUT 自报 member 与契约一致）",
              cross_ok, read=block_cross, error=read_cross["error"],
              contract_member=cross_member),
        check("f3-cross-stripe-full-read", "R5_DIRECT_READ",
              "整条带 1 的读取全部 direct 且逐块等于播种输入",
              stripe1_full_ok, blocks=[dict(lba=b["lba"], source=b["source"], hex=b["hex"])
                                       for b in stripe1_blocks]),
        check("f3-bad-stripe-still-recovers", "R6_SINGLE_REBUILD",
              "对照组：同一条带 0 的坏片请求仍由校验重建恢复 AA",
              bad_stripe_rebuild_ok, read=block_bad, error=read_bad_stripe["error"]),
        check("f3-contrast-rule-boundary", "R9_CROSS_STRIPE",
              "故障数同为一片时，请求条带决定规则：坏条带走 R6 重建，跨条带走 R5 直读",
              cross_ok and bad_stripe_rebuild_ok,
              contrast=dict(bad_stripe=0, cross_stripe=1,
                            bad_stripe_rule="R6_SINGLE_REBUILD", cross_stripe_rule="R5_DIRECT_READ")),
    ]
    return scenario_dict(
        f"cross-stripe-{spec.members}",
        f"成员数 {spec.members}：跨条带但只坏一片（条带 0/member-{member_a:02d}）与条带 1 请求对照",
        spec, root, checks,
        observations=dict(audit0=audit0, audit1=audit1,
                          read_cross=read_cross, read_stripe1=read_stripe1,
                          read_bad_stripe=read_bad_stripe, fault_set=fault_set),
        pair_rows=pair_rows[-1:],
    )


# --------------------------------------------------------------------------- #
# 场景 6（关键负对照）：映射层相邻数据槽对调 —— 写后读全对，独立物理核对抓到
# --------------------------------------------------------------------------- #


def scenario_swap_mapping(spec: C.Spec, root: Path) -> dict[str, Any]:
    array = make_array(root, spec)
    width = spec.width
    size = spec.block_bytes
    pair = spec.pair()
    payloads = [C.fault_seed_value(lba, size, width) for lba in range(2 * width)]

    roundtrip_pair = None
    roundtrip_all = None
    receipt = None
    with swapped_adjacent_mapping():
        receipt = array.write(0, payloads, None)
        roundtrip_pair = array.read(0, 2)
        roundtrip_all = array.read(0, 2 * width)

    # 补丁已还原；此后所有取证走独立预言机与只读目录。
    catalog = C.read_catalog(root)
    scan = C.scan_media(root)
    expected0 = {lba: payloads[lba] for lba in spec.stripe_lbas(0)}
    expected1 = {lba: payloads[lba] for lba in spec.stripe_lbas(1)}
    audit0 = C.audit_stripe(spec, root, scan, catalog, 0, expected0)
    audit1 = C.audit_stripe(spec, root, scan, catalog, 1, expected1)

    pair_blocks = roundtrip_pair["blocks"]
    pair_roundtrip_ok = (
        [block["hex"] for block in pair_blocks] == [pair["value_a_hex"], pair["value_b_hex"]]
        and all(block["source"] == "direct" for block in pair_blocks)
    )
    all_blocks = sorted(roundtrip_all["blocks"], key=lambda block: block["lba"])
    all_roundtrip_ok = (
        len(all_blocks) == 2 * width
        and all(block["hex"] == payloads[block["lba"]].hex() for block in all_blocks)
    )
    transposition = audit0["transposition"]
    caught = transposition is not None and any(
        f["code"] == "adjacent_data_slot_transposition" for f in audit0["findings"])
    parity_blind = bool(audit0["parity"] and audit0["parity"]["equation_ok"]
                        and audit0["parity"]["oracle_parity_match_file"])

    checks = [
        check("m1-symmetric-swap-roundtrip-perfect", "R10_SWAP_BLIND_SPOT",
              "映射中相邻数据槽对调后，普通写后读（同一套被污染映射）逐块全对且来源 direct",
              pair_roundtrip_ok and all_roundtrip_ok,
              pair_read=[dict(lba=b["lba"], member=b.get("member"), source=b["source"], hex=b["hex"])
                         for b in pair_blocks],
              all_blocks_match=all_roundtrip_ok,
              all_sources=sorted({b["source"] for b in all_blocks})),
        check("m1-independent-physical-audit-catches", "R1_PLACEMENT",
              "独立契约布局核对在成员文件字节层抓到相邻槽对调并给出具体地址/成员/路径",
              caught, transposition=transposition,
              positions=[position_of(audit0, 0), position_of(audit0, 1)],
              findings=audit0["findings"]),
        check("m1-parity-equation-still-holds", "R2_PARITY_EQUATION",
              "XOR 与槽序无关：对调后校验方程仍成立，证明必须独立核对地址-成员放置",
              parity_blind, parity=audit0["parity"]),
        check("m1-only-stripe0-mutated", "R1_PLACEMENT",
              "变异只影响条带 0；条带 1 的独立物理核对无发现",
              not audit1["findings"], findings=audit1["findings"]),
    ]
    return scenario_dict(
        f"swap-mapping-{spec.members}",
        f"成员数 {spec.members}：映射相邻槽对调负对照（选定对 "
        f"LBA{pair['lba_a']}/member-{pair['member_a']:02d} 与 "
        f"LBA{pair['lba_b']}/member-{pair['member_b']:02d}）",
        spec, root, checks,
        observations=dict(
            pair=pair,
            mutation="patch loom.writepath.locate/loom.readpath.locate: "
                     "stripe 0 的 data[0]<->data[1]（逻辑偏移 0/1 的物理成员互换）",
            receipt_versions=sorted(receipt["detail"]["versions"]),
            roundtrip_pair=[dict(lba=b["lba"], source=b["source"], hex=b["hex"])
                           for b in pair_blocks],
            transposition=transposition,
            audit0_findings=audit0["findings"],
        ),
    )


# --------------------------------------------------------------------------- #
# 场景 7：物理层直接交换相邻槽文件 —— 同一选定输入的物理对调与故障规则
# --------------------------------------------------------------------------- #


def scenario_swap_physical(spec: C.Spec, root: Path) -> dict[str, Any]:
    array, payloads, _receipt = seed_fault_array(spec, root)
    pair = spec.pair()
    member_a, member_b, member_c = pair["member_a"], pair["member_b"], spec.lba_member(2)

    catalog_before = C.read_catalog(root)
    scan_before = C.scan_media(root)
    vf_a = C.current_fragment(scan_before, catalog_before, 0, member_a)
    vf_b = C.current_fragment(scan_before, catalog_before, 0, member_b)
    before_a, before_b, after_a, after_b = swap_file_bytes(vf_a.path, vf_b.path)
    pre_swap_ok = before_a == payloads[0] and before_b == payloads[1]

    catalog = C.read_catalog(root)
    scan = C.scan_media(root)
    audit0 = C.audit_stripe(spec, root, scan, catalog, 0,
                            {lba: payloads[lba] for lba in spec.stripe_lbas(0)})

    read_c = loom_read(array, 2, 1)
    read_a = loom_read(array, 0, 1)
    block_c = read_c["result"]["blocks"][0] if read_c["ok"] else None
    err_a = read_a["error"]

    transposition = audit0["transposition"]
    checks = [
        check("m2-pre-swap-placement-confirmed", "R1_PLACEMENT",
              "物理交换前两文件字节分别等于选定 A/B 值",
              pre_swap_ok,
              file_a=C.relative_file(root, vf_a.path), file_b=C.relative_file(root, vf_b.path),
              before_a_hex=before_a.hex(), before_b_hex=before_b.hex()),
        check("m2-physical-swap-caught-by-byte-audit", "R1_PLACEMENT",
              "直接交换两个成员文件后，独立核对给出同一相邻对调签名与具体文件",
              transposition is not None, transposition=transposition,
              after_a_hex=after_a.hex(), after_b_hex=after_b.hex()),
        check("m2-parity-equation-survives-swap", "R2_PARITY_EQUATION",
              "物理换槽后 XOR 方程仍成立（校验无法识别槽位交换）",
              bool(audit0["parity"]["equation_ok"]), parity=audit0["parity"]),
        check("m2-intact-third-slot-direct", "R7_MULTI_FAULT_DIRECT",
              "交换造成两个槽摘要失效，但完好的第三槽 LBA2 仍 direct 返回 C3",
              bool(block_c and block_c["source"] == "direct"
                   and block_c["hex"] == payloads[2].hex()),
              read=block_c, error=read_c["error"], member=member_c),
        check("m2-swapped-pair-target-unrecoverable", "R8_UNRECOVERABLE",
              "经正确映射请求被换槽的 LBA0 时，双槽互坏使重建不可信，返回 unrecoverable",
              bool(not read_a["ok"] and err_a and err_a["code"] == "unrecoverable"
                   and err_a["details"].get("target") == member_a
                   and str(member_b) in err_a.get("details", {}).get("unavailable", {})),
              error=err_a),
    ]
    return scenario_dict(
        f"swap-physical-{spec.members}",
        f"成员数 {spec.members}：物理交换相邻数据槽文件（member-{member_a:02d}↔member-{member_b:02d}）",
        spec, root, checks,
        observations=dict(pair=pair, swapped_files=[
            C.relative_file(root, vf_a.path), C.relative_file(root, vf_b.path)],
            audit=audit0, read_c=read_c, read_a=read_a),
    )


# --------------------------------------------------------------------------- #
# 编排入口
# --------------------------------------------------------------------------- #


def _git_commit() -> str:
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,
                                capture_output=True, text=True, timeout=5, check=False)
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def run_audit(out_dir: Path | str = "audit-evidence", *, only: str | None = None,
              temp_arrays: bool = False) -> dict[str, Any]:
    out_path = Path(out_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = out_path / "runs" / f"{stamp}-{os.getpid()}"
    run_dir.mkdir(parents=True, exist_ok=True)

    temp_base: tempfile.TemporaryDirectory[str] | None = None
    if temp_arrays:
        temp_base = tempfile.TemporaryDirectory(prefix="loom-audit-arrays-")
        arrays_base = Path(temp_base.name)
    else:
        arrays_base = run_dir / "arrays"
        arrays_base.mkdir(parents=True, exist_ok=True)

    started = time.time()
    scenarios: list[dict[str, Any]] = []
    pair_table: list[dict[str, Any]] = []

    try:
        for geo in GEOMETRIES:
            big_spec = C.Spec(geo["members"], geo["stripes"], geo["block_bytes"])
            fault_spec = C.Spec(geo["members"], FAULT_STRIPES, geo["block_bytes"])
            tag = f"N{geo['members']}-B{geo['block_bytes']}"

            jobs: list[tuple[str, str, Callable[[Path], dict[str, Any]]]] = [
                ("rotation", f"rotation-{geo['members']}",
                 lambda root, g=geo: scenario_rotation(g, root)),
                ("boundary", f"boundary-{geo['members']}",
                 lambda root, s=fault_spec: scenario_boundary(s, root)),
                ("fault-single", f"fault-single-{geo['members']}",
                 lambda root, s=fault_spec, pt=pair_table: scenario_fault_single(s, root, pt)),
                ("fault-double", f"fault-double-{geo['members']}",
                 lambda root, s=fault_spec, pt=pair_table: scenario_fault_double(s, root, pt)),
                ("cross-stripe", f"cross-stripe-{geo['members']}",
                 lambda root, s=fault_spec, pt=pair_table: scenario_cross_stripe(s, root, pt)),
                ("swap-mapping", f"swap-mapping-{geo['members']}",
                 lambda root, s=fault_spec: scenario_swap_mapping(s, root)),
                ("swap-physical", f"swap-physical-{geo['members']}",
                 lambda root, s=fault_spec: scenario_swap_physical(s, root)),
            ]
            for _name, sid, factory in jobs:
                if only and only not in sid and only not in _name:
                    continue
                root = arrays_base / sid
                scenarios.append(factory(root))
    finally:
        if temp_base is not None:
            temp_base.cleanup()

    all_checks = [check for scenario in scenarios for check in scenario["checks"]]
    failed = [check for check in all_checks if not check["ok"]]
    report = dict(
        schema=C.AUDIT_SCHEMA,
        name="栅衡 Parity Loom 独立物理布局与故障边界核对",
        generated_at=datetime.now().isoformat(timespec="seconds"),
        duration_seconds=round(time.time() - started, 2),
        environment=dict(python=__import__("sys").version.split()[0],
                         platform=platform.platform(),
                         git_commit=_git_commit(),
                         cwd=str(Path.cwd())),
        command="python3 -m audit" + (f" --only {only}" if only else "")
        + (" --temp-arrays" if temp_arrays else ""),
        contract=dict(
            oracle="audit.contract（仅标准库，不导入 loom、不读取映射 API 输出）",
            formula="parity = stripe % members; data = 其余成员编号升序; "
                    "stripe,lba_offset = divmod(lba, members-1); parity_bytes = XOR(data_bytes)",
            geometries=[dict(members=g["members"], stripes=g["stripes"],
                             block_bytes=g["block_bytes"], written_stripes=g["written_stripes"])
                        for g in GEOMETRIES],
        ),
        rule_catalog=C.RULE_CATALOG,
        pair_fixture={f"N{g['members']}": C.Spec(g["members"], FAULT_STRIPES, g["block_bytes"]).pair()
                      for g in GEOMETRIES},
        pair_table=pair_table,
        scenarios=scenarios,
        summary=dict(
            scenarios_total=len(scenarios),
            scenarios_passed=sum(1 for s in scenarios if s["ok"]),
            checks_total=len(all_checks),
            checks_passed=len(all_checks) - len(failed),
            checks_failed=len(failed),
            failed_check_ids=[check["id"] for check in failed],
            ok=not failed,
        ),
        run_dir=str(run_dir),
    )
    write_outputs(report, run_dir, out_path)
    return report
