"""把核对结果渲染为机器可读 evidence.json 与值班可读 REPORT.md。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def write_outputs(report: dict[str, Any], run_dir: Path, out_dir: Path) -> tuple[Path, Path]:
    run_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    evidence_text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False)
    markdown = render_markdown(report)
    run_evidence = run_dir / "evidence.json"
    run_report = run_dir / "REPORT.md"
    latest_evidence = out_dir / "evidence.json"
    latest_report = out_dir / "REPORT.md"
    for path, content in ((run_evidence, evidence_text), (latest_evidence, evidence_text),
                          (run_report, markdown), (latest_report, markdown)):
        path.write_text(content, encoding="utf-8")
    return latest_report, latest_evidence


def _status(ok: bool) -> str:
    return "✅ PASS" if ok else "❌ FAIL"


def _short_hex(value: str | None, limit: int = 48) -> str:
    if not value:
        return "—"
    return value if len(value) <= limit else value[:limit] + f"…(+{len(value) - limit} chars)"


def _scenario_by_prefix(report: dict[str, Any], prefix: str) -> dict[str, Any] | None:
    for scenario in report["scenarios"]:
        if scenario["id"].startswith(prefix):
            return scenario
    return None


def render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    env = report["environment"]
    lines: list[str] = []
    add = lines.append

    add("# 栅衡 Parity Loom · 独立物理布局与故障边界核对报告")
    add("")
    add(f"- 生成时间：{report['generated_at']}（耗时 {report['duration_seconds']}s）")
    add(f"- 运行命令：`{report['command']}`")
    add(f"- Python：{env['python']} · 平台：{env['platform']} · 仓库提交：`{env['git_commit'][:12]}`")
    add(f"- 证据目录：`{report['run_dir']}`（含本报告与 `evidence.json`；场景阵列保留在其 `arrays/` 下）")
    add("")
    verdict = "**PASS — 全部核对检查通过**" if summary["ok"] else "**FAIL — 存在未通过检查，见第 9 节**"
    add(f"## 结论：{verdict}")
    add("")
    add(f"场景 {summary['scenarios_passed']}/{summary['scenarios_total']} 通过；"
        f"检查项 {summary['checks_passed']}/{summary['checks_total']} 通过。"
        "其中映射槽对调与物理换槽是**故意注入的负对照**：它们的预期结果正是"
        "“普通写后读全对 / 读规则报错，但独立物理核对必须抓到”，相关检查通过表示检测器有效。")
    add("")

    # 复跑指引（置顶，值班人员第一眼可见）
    add("## 0. 值班复跑")
    add("")
    add("```sh")
    add("# 在仓库根目录 /workspace 下；零第三方依赖，Python 3.11+")
    add("python3 -m audit")
    add("")
    add("# 只复跑对调/故障相关场景（id 子串匹配）")
    add("python3 -m audit --only swap")
    add("python3 -m audit --only fault-single")
    add("")
    add("# 阵列用系统临时目录、跑完即删（默认保留 audit-evidence/runs/<时间戳>/arrays/）")
    add("python3 -m audit --temp-arrays")
    add("```")
    add("")
    add("每次运行覆盖两种成员数（4 成员/16 字节块、5 成员/32 字节块），"
        "自动产出 `audit-evidence/REPORT.md`（最新）与带时间戳归档；"
        "完整机器证据在同目录 `evidence.json`，每条证据都带逻辑 LBA、契约成员、"
        "成员文件相对路径与完整十六进制字节。配套生产入口演练仍可用 "
        "`python3 -m examples.walk all` 复跑 HTTP/服务全流程。")
    add("")

    # 覆盖矩阵
    add("## 1. 覆盖矩阵（两种成员数）")
    add("")
    add("| 覆盖要求 | N=4, B=16 | N=5, B=32 | 证据场景 |")
    add("| --- | --- | --- | --- |")
    add("| 完整校验槽轮换（s%N 覆盖 0..N-1） | 条带 0–7，校验序列 0,1,2,3 各 2 次 | 条带 0–9，0..4 各 2 次 | `rotation-N` |")
    add("| 跨条带边界单笔写入 | LBA 2→3→4（条带0末槽→条带1前两槽） | LBA 3→4→5 | `boundary-N` |")
    add("| 写入的真实零块（显式全零载荷） | LBA 2、22 | LBA 2、37 | `rotation-N` / 检查 `rot-explicit-real-zero-blocks` |")
    add("| 从未发布的隐式零 | 条带 8、9（LBA 24 起） | 条带 10、11（LBA 40 起） | `rotation-N` / `rot-never-published-implicit-zero` |")
    add("| 同条带单片失效（命中坏槽 + 同条带相邻槽） | member-01 损坏 | member-01 损坏 | `fault-single-N` |")
    add("| 同条带双片失效：请求落完好数据 | LBA 2→member-03 direct | LBA 2→member-03 direct | `fault-double-N` |")
    add("| 同条带双片失效：请求落损坏数据 | LBA 0/1 → `unrecoverable` | 同左 | `fault-double-N` |")
    add("| 跨条带但只坏一片对照 | 条带0坏 member-01；条带1 LBA3 direct | 条带0坏 member-01；条带1 LBA4 direct | `cross-stripe-N` |")
    add("| 相邻数据槽对调：映射变异负对照 | LBA0↔LBA1 槽序对调 | 同左 | `swap-mapping-N` |")
    add("| 相邻槽物理交换负对照 | member-01↔member-02 文件交换 | 同左 | `swap-physical-N` |")
    add("")

    # 预言机
    add("## 2. 独立核对方法（不依赖被验证的映射输出）")
    add("")
    add("- 预言机 `audit/contract.py` 只用 Python 标准库，**不导入 `loom`、不调用 `/loom-api/map`**；"
        "期望布局直接按仓库契约公式独立计算：`parity = stripe % N`，数据槽为其余成员编号升序，"
        "`stripe, offset = divmod(lba, N-1)`。")
    add("- 物理证据通过直接枚举 `member-media/member-NN/epoch-??????/*.blk` 获得"
        "（文件名含条带号与版本 token），并用只读 SQLite 连接读取 `loom.sqlite3` 的当前 token/摘要作交叉引用；"
        "定位当前文件靠扫描到的 token 匹配，而不是调用 `loom.media.Media.path`。")
    add("- 每个位置同时落到三个锚点：**逻辑地址**（LBA/条带/偏移）、**本地成员文件字节**"
        "（契约成员路径 + 实际 hex）、**该位置校验结果**（校验文件 hex、数据文件 XOR hex、独立期望校验 hex、方程是否成立）。")
    add("- 被验证系统是真实 `loom.service.Array`（与 HTTP 路由同一业务入口）；故障全部通过"
        "直接改写/交换成员文件施加，目录中成员仍为 online，模拟介质级缺陷而非操作台隔离。")
    add("")

    # 轮换表
    add("## 3. 完整校验槽轮换与逐槽放置")
    add("")
    for geo in report["contract"]["geometries"]:
        sid = f"rotation-{geo['members']}"
        scenario = _scenario_by_prefix(report, sid)
        add(f"### 成员数 N={geo['members']}（块 {geo['block_bytes']}B，阵列 {geo['stripes']} 条带，"
            f"前 {geo['written_stripes']} 条带已发布）")
        add("")
        if scenario is None:
            add(f"（场景 {sid} 未运行，可能使用了 --only）")
            add("")
            continue
        add("| 条带 s | 契约校验成员 s%N | 数据槽顺序（成员 → LBA） | 独立 XOR 方程 | 物理发现 |")
        add("| --- | --- | --- | --- | --- |")
        for row in scenario["observations"].get("rotation_map", []):
            mapping = "，".join(f"m{m['member']}→LBA{m['lba']}" for m in row["data_slots"])
            add(f"| {row['stripe']} | member-{row['parity_member']:02d} | {mapping} | "
                f"{'成立' if row['equation_ok'] else '不成立'} | {row['findings']} |")
        implicit = scenario["observations"].get("implicit", [])
        if implicit:
            add("")
            add("未发布条带（隐式零）：")
            add("")
            add("| 条带 | 首个 LBA | 目录指针 | 物理片段文件数 | loom 来源 | loom 字节 |")
            add("| --- | --- | --- | --- | --- | --- |")
            for item in implicit:
                add(f"| {item['stripe']} | {item['lba']} | "
                    f"{'有' if item['catalog_published'] else '无'} | {len(item['physical_fragments'])} | "
                    f"`{item['loom_source']}` | `{_short_hex(item['loom_hex'], 24)}` |")
        zeros = scenario["observations"].get("zero_blocks", [])
        if zeros:
            add("")
            add("显式写入的真实零块：")
            add("")
            add("| LBA | 条带/偏移 | 契约成员文件 | 文件实际字节 | 目录摘要 | loom 读来源 |")
            add("| --- | --- | --- | --- | --- | --- |")
            for z in zeros:
                add(f"| {z['lba']} | {z['stripe']}/{z['offset']} | `{z['file']}` | "
                    f"`{_short_hex(z['file_hex'], 24)}` | {'吻合' if z['catalog_digest_ok'] else '不符'} | "
                    f"`{z['loom_source']}` |")
        add("")

    # 跨条带边界
    add("## 4. 跨条带边界写入证据")
    add("")
    for n in (4, 5):
        scenario = _scenario_by_prefix(report, f"boundary-{n}")
        if scenario is None:
            continue
        add(f"### N={n}")
        add("")
        add("| 请求块序 | LBA | 条带/偏移 | 契约成员 | 是否请求显式值 | 文件字节核对 | 文件 |")
        add("| --- | --- | --- | --- | --- | --- | --- |")
        for row in scenario["observations"].get("crossing", []):
            if not row["requested"]:
                continue
            add(f"| — | {row['lba']} | {row['stripe']}/{row['offset']} | member-{row['member']:02d} | 是 | "
                f"{'一致' if row['byte_match'] else '不一致'} `{_short_hex(row['actual_hex'], 24)}` | "
                f"`{row['file']}` |")
        add("")
        for check in scenario["checks"]:
            if check["id"] in ("bnd-receipt-crosses-two-stripes", "bnd-readback",
                              "bnd-assembled-slots-published-as-real-zero"):
                add(f"- {_status(check['ok'])} `{check['id']}` {check['title']}")
                ev = check["evidence"]
                if check["id"] == "bnd-receipt-crosses-two-stripes":
                    add(f"  - 回执版本：`{ev.get('versions')}`")
                if check["id"] == "bnd-assembled-slots-published-as-real-zero":
                    add(f"  - 未请求补零槽 LBA {ev.get('lba')} → `{ev.get('file')}`，"
                        f"实际 `{_short_hex(ev.get('actual_hex'), 24)}`，摘要有效={ev.get('catalog_digest_ok')}")
        add("")

    # 故障矩阵
    add("## 5. 故障边界矩阵（临时阵列 + 物理注入）")
    add("")
    add("故障均为直接改写成员文件（等长垃圾字节，命中 `bad_digest`），目录拓扑保持 online；"
        "每个场景的完整证据在 `evidence.json` 的 `scenarios[].observations`。")
    add("")
    for sid_prefix, title in (
        ("fault-single-", "5.1 同条带单片失效：命中坏槽（R6 重建）vs 仅同条带相邻槽（R5 直读）"),
        ("fault-double-", "5.2 同条带双片失效：完好数据请求（R7 直读）vs 损坏数据请求（R8 不可恢复）"),
        ("cross-stripe-", "5.3 跨条带但只坏一片（R9 条带隔离）对照"),
    ):
        add(f"### {title}")
        add("")
        for n in (4, 5):
            scenario = _scenario_by_prefix(report, f"{sid_prefix}{n}")
            if scenario is None:
                continue
            add(f"**N={n} — 阵列根：`{scenario['root']}`**")
            add("")
            add("| 检查 | 规则 | 结果 | 关键证据 |")
            add("| --- | --- | --- | --- |")
            for check in scenario["checks"]:
                key = _check_key_evidence(check)
                add(f"| {check['title']} | `{check['rule']}` | {_status(check['ok'])} | {key} |")
            add("")
            if scenario.get("pair_rows"):
                add("判别记录：")
                add("")
                add("| 请求 | LBA→成员 | 目标槽坏? | 同条带坏槽 | loom 结果 | 字节核对 | 规则 |")
                add("| --- | --- | --- | --- | --- | --- | --- |")
                for row in scenario["pair_rows"]:
                    add(f"| {row['request']} | {row['lba']}→m{row['contract_member']:02d} | "
                        f"{'是' if row['target_slot_bad'] else '否'} | {row.get('bad_slots_in_stripe')} | "
                        f"`{row['loom_outcome']}` | {'✓' if row['bytes_match'] else '✗'} | `{row['rule']}` |")
                add("")

    # 对调选定输入专题
    add("## 6. 选定对调输入：一个地址/值组同时验证“读回盲区”与“坏槽判别”")
    add("")
    add("选定输入（两种成员数共用同一语义对，条带 0 校验槽恒为 member-00）：")
    add("")
    add("| 角色 | 逻辑地址 | 条带/偏移 | 契约成员文件 | 写入值（完整 hex） | 标记 |")
    add("| --- | --- | --- | --- | --- | --- |")
    for n in (4, 5):
        pair = report["pair_fixture"][f"N{n}"]
        add(f"| N={n} A（相邻数据槽 1） | LBA {pair['lba_a']} | {pair['stripe_a']}/{pair['offset_a']} | "
            f"`member-media/member-{pair['member_a']:02d}/epoch-000000/00000-<token>.blk` | "
            f"`{pair['value_a_hex']}` | `{pair['marker_a']}` 填充 |")
        add(f"| N={n} B（相邻数据槽 2） | LBA {pair['lba_b']} | {pair['stripe_b']}/{pair['offset_b']} | "
            f"`member-media/member-{pair['member_b']:02d}/epoch-000000/00000-<token>.blk` | "
            f"`{pair['value_b_hex']}` | `{pair['marker_b']}` 填充 |")
    add("")
    add("### 6.1 映射对调负对照（`swap-mapping-N`）")
    add("")
    add("做法：在进程内把 `loom.writepath.locate` 与 `loom.readpath.locate` 临时替换为"
        "“条带 0 的 `data[0]↔data[1]`”对调映射（写读共用同一缺陷计算），用上述 A/B 输入写入并普通读回；"
        "随后还原补丁，由不依赖 loom 的契约预言机直接核对文件字节。")
    add("")
    for n in (4, 5):
        scenario = _scenario_by_prefix(report, f"swap-mapping-{n}")
        if scenario is None:
            continue
        trans = scenario["observations"].get("transposition")

        def check_ok(check_id: str) -> bool:
            return next(c for c in scenario["checks"] if c["id"] == check_id)["ok"]

        if trans:
            signature = (
                f"LBA{trans['lba_a']} 的值出现在 member-{trans['slot_b']:02d}，"
                f"LBA{trans['lba_b']} 的值出现在 member-{trans['slot_a']:02d}"
            )
            implicated = f"`{trans['file_a']}` ↔ `{trans['file_b']}`"
        else:
            signature = "未检出"
            implicated = "—"
        add(f"- N={n}：写后读全对检查 {_status(check_ok('m1-symmetric-swap-roundtrip-perfect'))}；"
            f"物理抓到对调 {_status(check_ok('m1-independent-physical-audit-catches'))}；"
            f"对调签名：{signature}。")
        add(f"  -  涉及文件：{implicated}")
        add(f"  -  校验方程在对调后仍成立 = {check_ok('m1-parity-equation-still-holds')}"
            "（XOR 与槽序无关，所以单看校验/读回无法发现映射缺陷）。")
    add("")
    add("### 6.2 物理换槽负对照（`swap-physical-N`）")
    add("")
    add("把干净写入后的 member-01/member-02 当前文件字节直接交换：独立核对得到同一对调签名；"
        "栅衡正确映射下读 LBA0 因两个槽摘要同时失效而返回 `unrecoverable`（details.target=1，"
        "unavailable 含 member-02=bad_digest），而第三槽 LBA2（C3）仍 direct。")
    add("")
    for n in (4, 5):
        scenario = _scenario_by_prefix(report, f"swap-physical-{n}")
        if scenario is None:
            continue
        trans = scenario["observations"].get("audit", {}).get("transposition")

        def m2_ok(check_id: str) -> bool:
            return next(c for c in scenario["checks"] if c["id"] == check_id)["ok"]

        sig = (f"LBA{trans['lba_a']}↔LBA{trans['lba_b']}、"
               f"m{trans['slot_a']:02d}↔m{trans['slot_b']:02d}" if trans else "未检出")
        add(f"- N={n}：物理换槽被字节核对抓到 {_status(m2_ok('m2-physical-swap-caught-by-byte-audit'))}"
            f"（签名 {sig}）；方程仍成立={m2_ok('m2-parity-equation-survives-swap')}；"
            f"完好第三槽直读 {_status(m2_ok('m2-intact-third-slot-direct'))}；"
            f"被换对目标读失败 {_status(m2_ok('m2-swapped-pair-target-unrecoverable'))}。")
    add("")
    add("### 6.3 用同一组输入区分“命中坏槽”与“仅与坏槽同条带”")
    add("")
    add("| 几何 | 情形 | 输入请求 | 目标契约成员 | 目标文件独立判定 | 同条带坏槽 | 栅衡读取规则与结果 |")
    add("| --- | --- | --- | --- | --- | --- | --- |")
    for row in report["pair_table"]:
        if "F1" in row["case"]:
            add(f"| {row['geometry']} | {row['case']} | {row['request']} | "
                f"member-{row['contract_member']:02d} (LBA {row['lba']}) | "
                f"{'坏（字节不符）' if row['target_slot_bad'] else '完好'} | {row.get('bad_slots_in_stripe')} | "
                f"`{row['rule']}` → `{row['loom_outcome']}`，字节核对 {'✓' if row['bytes_match'] else '✗'} |")
    add("")
    add("结论：LBA 0 的请求**命中**被损坏的 member-01，走 R6 校验重建；LBA 1 的请求只是"
        "**与坏槽同处条带 0**，其目标 member-02 文件完好，走 R5 直接读取——两者在同一次 "
        "`read(start=0,count=2)` 中分别给出 `reconstructed` 与 `direct`。双片场景进一步给出 "
        "R7（目标完好仍直读）与 R8（目标损坏且第二片不可信 → 整读失败并定位）的边界。")
    add("")

    # 规则索引
    add("## 7. 物理映射 / 故障读取规则索引（失效时看哪条）")
    add("")
    add("| rule_id | 层 | 契约规则 | 失效时证据定位 |")
    add("| --- | --- | --- | --- |")
    for rule in report["rule_catalog"]:
        add(f"| `{rule['rule_id']}` | {rule['layer']} | {rule['statement']} | {rule['failure_evidence']} |")
    add("")

    # 全部检查清单
    add("## 8. 全部检查清单")
    add("")
    for scenario in report["scenarios"]:
        add(f"### {_status(scenario['ok'])} `{scenario['id']}` — {scenario['title']}")
        add("")
        add("| 检查 ID | 规则 | 结果 | 标题 |")
        add("| --- | --- | --- | --- |")
        for check in scenario["checks"]:
            add(f"| `{check['id']}` | `{check['rule']}` | {_status(check['ok'])} | {check['title']} |")
        add("")

    # 失败定位指引
    add("## 9. 值班定位指引")
    add("")
    if summary["ok"]:
        add("本次运行所有检查通过，说明：契约公式计算的物理布局与真实成员文件字节一致、"
            "轮换完整、零语义正确、四条故障读取边界（R5–R8）与条带隔离（R9）行为符合契约，"
            "且核对器自身能在映射对调负对照中报警。")
    else:
        add("**存在失败检查。** 按以下顺序定位：")
        for check_id in summary["failed_check_ids"]:
            add(f"- 失败检查 `{check_id}`：在 `evidence.json` 中搜索该 id，查看 `evidence` 内的 "
                "`position/file/expected_hex/actual_hex/error/details`。")
    add("")
    add("1. 打开对应场景根目录（报告各场景给出 `root`，默认在 "
        "`audit-evidence/runs/<时间戳>-<pid>/arrays/<场景id>/`）。")
    add("2. 按证据中的 `file` 相对路径直接查看成员文件，例如：")
    add("   `xxd audit-evidence/runs/<run>/arrays/fault-single-4/member-media/member-01/epoch-000000/00000-<token>.blk`")
    add("3. 对照第 7 节规则表判断失效环节：`R1_PLACEMENT` 失败查 `loom/layout.py` 的 "
        "`locate()`（校验取模与数据成员序）及写/读是否共用同一计算；`R2` 查 `loom/codec.py`；"
        "`R3/R4` 查 `loom/catalog.py` 发布事务与 `loom/writepath.py` 组装；"
        "`R5–R8` 查 `loom/decode.py` 的 `Decoder.read/reconstruct` 与 `loom/readpath.py` 的逐块迭代；"
        "`R9` 查条带分组 `loom/layout.groups`。")
    add("4. 用 `python3 -m audit --only <场景id子串>` 单独复跑；把 `evidence.json` 与本报告随工单交接。")
    add("")
    add("---")
    add("本报告由 `audit/report.py` 从 `evidence.json` 渲染；套件不依赖第三方包，可离线重复运行。")
    return "\n".join(lines) + "\n"


def _check_key_evidence(check: dict[str, Any]) -> str:
    ev = check.get("evidence", {})
    parts: list[str] = []
    if "position" in ev and isinstance(ev["position"], dict):
        p = ev["position"]
        if p.get("member") is not None:
            parts.append(f"m{p['member']:02d}/LBA{p.get('lba')}={p.get('health')}")
    if "positions" in ev and isinstance(ev["positions"], list):
        parts.append("positions=" + ",".join(
            f"m{p.get('member')}:{p.get('health')}" for p in ev["positions"]
            if isinstance(p, dict)))
    if isinstance(ev.get("read"), dict) and ev["read"]:
        read = ev["read"]
        parts.append(f"read LBA{read.get('lba')}→m{read.get('member'):02d} {read.get('source')} "
                     f"{_short_hex(read.get('hex'), 16)}")
    if isinstance(ev.get("probe"), dict) and ev["probe"]:
        probe = ev["probe"]
        parts.append(f"probe state={probe.get('state')} invalid={probe.get('invalid')}")
    if "error" in ev and isinstance(ev["error"], dict) and ev["error"]:
        err = ev["error"]
        details = err.get("details") or {}
        parts.append(f"{err.get('code')} target={details.get('target')} "
                     f"unavailable={details.get('unavailable')}")
    if "loom_source" in ev:
        parts.append(f"loom={ev['loom_source']}")
    if "sources" in ev:
        parts.append("sources=" + ",".join(ev["sources"]))
    if "transposition" in ev and ev["transposition"]:
        t = ev["transposition"]
        parts.append(f"swap LBA{t['lba_a']}↔LBA{t['lba_b']} m{t['slot_a']:02d}↔m{t['slot_b']:02d}")
    if "versions" in ev:
        parts.append(f"versions={ev['versions']}")
    if "covered" in ev:
        parts.append(f"covered={ev['covered']}")
    if "zero_blocks" in ev:
        parts.append(f"zero_blocks={len(ev['zero_blocks'])}")
    if "stripes" in ev and isinstance(ev["stripes"], list) and ev["stripes"] and isinstance(ev["stripes"][0], dict):
        parts.append(f"implicit={len(ev['stripes'])}")
    if "catalog_digest_ok" in ev:
        parts.append(f"digest_ok={ev['catalog_digest_ok']}")
    text = "；".join(parts)
    return _short_hex(text, 160) if text else ("见 evidence.json" if ev else "—")
