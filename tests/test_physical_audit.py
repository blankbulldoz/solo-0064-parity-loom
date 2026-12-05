"""独立物理核对套件的 unittest 入口。

运行：
    python3 -m unittest discover -s tests -v

它会在临时目录中完整执行 ``python3 -m audit`` 的同一编排，并断言：
* 两种成员数下全部 14 个场景 / 92 项检查通过；
* 映射槽对调负对照确实“写后读全对但被物理核对抓到”；
* 双片故障的失败边界与跨条带对照证据齐全；
* 独立预言机 ``audit.contract`` 不导入 loom（期望来源独立性的静态约束）。
"""

import json
import tempfile
import unittest
from pathlib import Path

from audit.runner import run_audit

REPO_ROOT = Path(__file__).resolve().parent.parent


class PhysicalAuditSuiteTest(unittest.TestCase):
    report: dict

    @classmethod
    def setUpClass(cls) -> None:
        cls._temp = tempfile.TemporaryDirectory(prefix="loom-audit-unittest-")
        out = Path(cls._temp.name) / "audit-evidence"
        cls.report = run_audit(out)
        cls.out = out

    @classmethod
    def tearDownClass(cls) -> None:
        cls._temp.cleanup()

    def _scenario(self, sid: str) -> dict:
        return next(s for s in self.report["scenarios"] if s["id"] == sid)

    def _check(self, sid: str, check_id: str) -> dict:
        scenario = self._scenario(sid)
        return next(c for c in scenario["checks"] if c["id"] == check_id)

    def test_overall_suite_passes(self) -> None:
        summary = self.report["summary"]
        self.assertEqual(summary["checks_failed"], 0,
                         msg=f"失败检查：{summary['failed_check_ids']}；"
                             f"证据：{self.out / 'evidence.json'}")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["scenarios_total"], 14)
        self.assertEqual(summary["scenarios_passed"], 14)

    def test_evidence_artifacts_written(self) -> None:
        self.assertTrue((self.out / "REPORT.md").is_file())
        evidence = json.loads((self.out / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence["schema"], "parity-loom-physical-audit/1")
        self.assertIn("pair_table", evidence)

    def test_rotation_complete_for_both_member_counts(self) -> None:
        for n in (4, 5):
            check = self._check(f"rotation-{n}", "rot-complete-parity-rotation")
            self.assertTrue(check["ok"], msg=check)
            self.assertEqual(check["evidence"]["covered"], list(range(n)))
            placement = self._check(f"rotation-{n}",
                                   "rot-all-positions-match-contract-bytes")
            self.assertTrue(placement["ok"], msg=placement["evidence"].get("findings"))
            zeros = self._check(f"rotation-{n}", "rot-explicit-real-zero-blocks")
            self.assertTrue(zeros["ok"])
            implicit = self._check(f"rotation-{n}", "rot-never-published-implicit-zero")
            self.assertTrue(implicit["ok"])

    def test_failure_boundaries_for_both_member_counts(self) -> None:
        for n in (4, 5):
            single = self._check(f"fault-single-{n}",
                                 "f1-loom-hits-bad-slot-and-rebuilds")
            self.assertTrue(single["ok"])
            neighbor = self._check(f"fault-single-{n}",
                                   "f1-loom-neighbor-same-stripe-direct")
            self.assertTrue(neighbor["ok"])
            double_intact = self._check(f"fault-double-{n}",
                                        "f2-request-on-intact-data-direct")
            self.assertTrue(double_intact["ok"])
            double_bad = self._check(f"fault-double-{n}",
                                      "f2-request-on-corrupt-a-fails-unrecoverable")
            self.assertTrue(double_bad)
            details = double_bad["evidence"]["error"]["details"]
            self.assertEqual(details["stripe"], 0)
            self.assertEqual(details["target"], 1)
            self.assertIn("2", details["unavailable"])
            cross = self._check(f"cross-stripe-{n}", "f3-cross-stripe-request-direct")
            self.assertTrue(cross["ok"])

    def test_swap_blind_spot_is_demonstrated_and_caught(self) -> None:
        for n in (4, 5):
            roundtrip = self._check(f"swap-mapping-{n}",
                                    "m1-symmetric-swap-roundtrip-perfect")
            caught = self._check(f"swap-mapping-{n}",
                                 "m1-independent-physical-audit-catches")
            parity = self._check(f"swap-mapping-{n}",
                                 "m1-parity-equation-still-holds")
            # 负对照的核心：被污染映射下普通读回全对……
            self.assertTrue(roundtrip["ok"])
            self.assertTrue(roundtrip["evidence"]["all_blocks_match"])
            # ……但独立物理核对必须抓到相邻槽对调，且校验方程本身看不到槽序问题。
            self.assertTrue(caught["ok"], msg=caught["evidence"])
            transposition = caught["evidence"]["transposition"]
            self.assertEqual((transposition["lba_a"], transposition["lba_b"]), (0, 1))
            self.assertEqual((transposition["slot_a"], transposition["slot_b"]), (1, 2))
            self.assertTrue(parity["ok"])

    def test_oracle_is_independent_of_loom(self) -> None:
        source = (REPO_ROOT / "audit" / "contract.py").read_text(encoding="utf-8")
        for line in source.splitlines():
            stripped = line.strip()
            self.assertFalse(stripped.startswith("import loom"),
                             "契约预言机不得导入 loom")
            self.assertFalse(stripped.startswith("from loom"),
                             "契约预言机不得从 loom 导入")


if __name__ == "__main__":
    unittest.main(verbosity=2)
