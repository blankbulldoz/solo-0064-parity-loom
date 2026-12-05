"""``python3 -m audit`` 命令行入口。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .runner import run_audit


def print_console(report: dict) -> None:
    summary = report["summary"]
    print("=" * 78)
    print("栅衡 Parity Loom · 独立物理布局与故障边界核对")
    print("=" * 78)
    for scenario in report["scenarios"]:
        mark = "PASS" if scenario["ok"] else "FAIL"
        passed = sum(1 for check in scenario["checks"] if check["ok"])
        total = len(scenario["checks"])
        print(f"[{mark}] {scenario['id']:<22} {passed:>2}/{total:<2} {scenario['title']}")
        for check in scenario["checks"]:
            if not check["ok"]:
                print(f"        ✗ {check['id']} ({check['rule']}) — {check['title']}")
    print("-" * 78)
    print(f"场景 {summary['scenarios_passed']}/{summary['scenarios_total']} 通过；"
          f"检查 {summary['checks_passed']}/{summary['checks_total']} 通过。")
    if summary["failed_check_ids"]:
        print("失败检查：" + ", ".join(summary["failed_check_ids"]))
    latest_report = Path(report["run_dir"]).parent.parent / "REPORT.md"
    latest_evidence = Path(report["run_dir"]).parent.parent / "evidence.json"
    print(f"报告：{latest_report}")
    print(f"证据：{latest_evidence}")
    print(f"归档：{report['run_dir']}")
    print("=" * 78)
    print("AUDIT RESULT: " + ("PASS" if summary["ok"] else "FAIL"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m audit",
        description="栅衡独立物理布局与故障边界核对（不依赖 loom 映射输出作为期望来源）",
    )
    parser.add_argument("--out", default="audit-evidence",
                        help="证据输出根目录（默认 ./audit-evidence）")
    parser.add_argument("--only", default=None,
                        help="只运行 id/名称包含该子串的场景，例如 --only swap / --only fault-single")
    parser.add_argument("--temp-arrays", action="store_true",
                        help="场景阵列放在系统临时目录并在结束后删除（默认保留在本次 run 的 arrays/ 下）")
    args = parser.parse_args(argv)

    report = run_audit(Path(args.out), only=args.only, temp_arrays=args.temp_arrays)
    print_console(report)
    return 0 if report["summary"]["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
