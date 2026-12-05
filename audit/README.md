# 栅衡独立物理核对套件（physical audit）

这套套件回答一个读回自测回答不了的问题：**栅衡的读回正常，是否只是因为读和写用了同一套地址计算？**

它用一个**完全独立的契约预言机**（`audit/contract.py`，只依赖 Python 标准库，不导入 `loom`、不读 `/loom-api/map`）按仓库契约公式重新计算每个逻辑块应在哪个成员的哪个文件里、校验字节应当是什么，再直接枚举本地成员目录文件、直读 `loom.sqlite3` 交叉引用，与真实 `loom.service.Array` 的写读结果并排比对。故障全部通过直接改写/交换成员文件施加（目录拓扑保持 online，模拟介质级失效）。

## 一键复跑

```sh
# 从仓库根目录 /workspace；Python 3.11+，无第三方依赖、无网络、无浏览器
python3 -m audit
```

退出码 `0` = 全部检查通过（含故意注入的对调负对照被正确捕获）；`1` = 有检查失败，控制台会列出失败检查 ID。

其他入口：

```sh
python3 -m unittest discover -s tests -v   # 同一编排的 unittest 封装（6 个测试）
python3 -m audit --only swap               # 只跑 id/名称含 swap 的场景
python3 -m audit --only fault-single-4     # 只跑 N=4 单片失效场景
python3 -m audit --temp-arrays             # 场景阵列放系统临时目录，跑完删除
python3 -m audit --out /path/to/evidence   # 自定义证据根目录
```

每次运行产出：

- `audit-evidence/REPORT.md`、`audit-evidence/evidence.json`：**最新一次**报告与全量机器证据；
- `audit-evidence/runs/<YYYYMMDD-HHMMSS>-<pid>/REPORT.md` 与 `evidence.json`：当次归档；
- `audit-evidence/runs/<run>/arrays/<场景id>/`：14 个临时阵列的完整根目录（默认保留），
  内含 `loom.sqlite3` 与 `member-media/member-NN/epoch-000000/*.blk`，可直接 `xxd` 复查。
  加 `--temp-arrays` 则阵列用完即删，但所有字节/路径/错误细节仍保存在 `evidence.json`。

## 覆盖内容（两种成员数）

| 几何 | 用途 |
| --- | --- |
| N=4，10 条带，16B 块，前 8 条带发布 | 轮换序列 0,1,2,3 各两次；隐式条带 8/9 |
| N=5，12 条带，32B 块，前 10 条带发布 | 轮换序列 0..4 各两次；隐式条带 10/11 |
| N=4 / N=5，各 4 条带，同块长 | 边界写入、故障矩阵、对调负对照 |

每个成员数都执行 7 个场景（共 14 场景、92 项断言）：

1. `rotation-N` — 全量确定性写入后逐条带核对：校验成员 `s%N` 轮换完整、每个 LBA 字节在契约成员当前文件中、XOR 方程与独立期望校验成立、目录摘要吻合；含**显式全零块**（LBA 2 与轮换末条带的偏移 1）和**从未发布的隐式零**（未写条带无指针无文件、读来源 `implicit`），以及已发布→未发布的同请求跨界读。
2. `boundary-N` — 单笔写从条带 0 末偏移跨到条带 1（N=4：LBA 2,3,4；N=5：LBA 3,4,5），核对回执版本 `{'0','1'}`、三块落点与两条带校验；并验证请求未覆盖的同条带槽位按组装补零并发布为真实零文件。
3. `fault-single-N` — 物理损坏条带 0 的 member-01（选定对 A 槽，LBA 0）：预言机定位坏槽、独立 XOR 复原 AA；栅衡读 LBA0 为 `reconstructed`，同条带相邻 LBA1（member-02，55）为 `direct`；探针 `state=recoverable, invalid=[1]`。
4. `fault-double-N` — 损坏 member-01 与 member-02（选定对两个槽）：读完好 LBA2（member-03，C3）仍 `direct`（R7）；读损坏 LBA0/LBA1 均返回 `unrecoverable`，`details` 精确给出 `stripe/target/unavailable`（R8）；整条带读在首个不可恢复目标处整体失败；条带 1 的 D4 请求不受影响；探针 `state=unavailable, invalid=[1,2]`。
5. `cross-stripe-N` — 只坏条带 0 一片，对照读条带 1 首块（LBA=width，契约 member-00，D4）为 `direct`，而坏条带 LBA0 仍重建恢复（R9）。
6. `swap-mapping-N` — **关键负对照**：进程内把 `loom.writepath.locate`/`loom.readpath.locate` 临时替换为“条带 0 的 `data[0]↔data[1]`”对调映射（写读共用同一缺陷计算），用选定输入 `LBA0=AA…`（契约 member-01）、`LBA1=55…`（契约 member-02）写入并普通读回——**逐块全对、来源全 direct**；还原补丁后，独立预言机在文件字节层抓到 `adjacent_data_slot_transposition`（AA 出现在 member-02 文件、55 出现在 member-01 文件），而 XOR 校验方程依然成立。
7. `swap-physical-N` — 干净写入后直接交换 member-01/member-02 的当前文件字节：同一对调签名被物理核对抓到；栅衡正确映射下两个槽摘要互失效，读 LBA0 返回 `unrecoverable`，第三槽 LBA2 仍 direct。

选定对的完整 hex、路径与判别表见 `REPORT.md` 第 6 节与 `evidence.json` 的 `pair_fixture` / `pair_table`。

## 证据怎么定位到人/地址/成员

`evidence.json` 中每个检查项（`scenarios[].checks[]`）都带 `id`、`rule` 和 `evidence`；
每条位置证据（`scenarios[].observations.audit*.positions[]`）包含：

```json
{
  "lba": 0, "stripe": 0, "offset": 0, "member": 1, "role": "data",
  "file": "member-media/member-01/epoch-000000/00000-<token>.blk",
  "state": "byte_mismatch", "health": "byte_mismatch",
  "catalog_digest_ok": false,
  "expected_hex": "aaaaaaaa...", "actual_hex": "dedede..."
}
```

故障读取错误原样记录栅衡异常信封（与 HTTP `/loom-api/read` 的 409 响应同构）：

```json
{ "code": "unrecoverable", "status": 409,
  "details": { "stripe": 0, "target": 1, "unavailable": {"2": "bad_digest"} } }
```

手动复查示例：

```sh
RUN=audit-evidence/runs/<时间戳>-<pid>
xxd "$RUN/arrays/fault-single-4/member-media/member-01/epoch-000000/00000-*.blk"
python3 -c "import sqlite3; c=sqlite3.connect('$RUN/arrays/fault-single-4/loom.sqlite3'); \
print(c.execute('select stripe,token,digests from stripes').fetchall())"
```

## 失效时看哪条规则（rule_id）

报告第 7 节有完整索引。速查：

| 现象/检查失败 | 规则 | 先看的源码 |
| --- | --- | --- |
| 字节落在错误成员、轮换序列错、相邻槽对调 | `R1_PLACEMENT` | `loom/layout.py::locate`（`parity=stripe%members`、`data` 成员序）、`loom/layout.py::groups` |
| 校验文件≠数据 XOR | `R2_PARITY_EQUATION` | `loom/codec.py::combine/encode` |
| 指针/当前文件/摘要不一致、零块未落盘 | `R3_PUBLISH` | `loom/writepath.py`、`loom/catalog.py::View.publish`、`loom/media.py` |
| 未发布条带读不出 implicit 零 | `R4_IMPLICIT_ZERO` | `loom/readpath.py`（`stripe is None` 分支） |
| 目标完好却未 direct | `R5_DIRECT_READ` | `loom/decode.py::Decoder.read`、`loom/media.py::inspect` |
| 单片坏未重建/重建值错 | `R6_SINGLE_REBUILD` | `loom/decode.py::reconstruct` |
| 多片坏时完好目标被连累 | `R7_MULTI_FAULT_DIRECT` | `loom/decode.py::read` 的“先看目标”顺序 |
| 双片坏请求坏槽未报 unrecoverable / details 不全 | `R8_UNRECOVERABLE` | `loom/decode.py::reconstruct` 的 unavailable 收集、`loom/readpath.py` 逐块迭代 |
| 邻条带故障影响本条带请求 | `R9_CROSS_STRIPE` | `loom/layout.py::groups` 条带分组、`loom/readpath.py` |
| 映射对调但普通读回全对（验证方法本身的盲区） | `R10_SWAP_BLIND_SPOT` | 本套件 `swap-mapping-*` 负对照 |

若将来栅衡出现真实映射回归，`python3 -m audit` 会在 `rotation-*`/`boundary-*` 场景直接 FAIL
并给出 `position_*` findings 与 `adjacent_data_slot_transposition` 诊断；
若故障读取规则被改坏，`fault-*`/`cross-stripe-*` 的断言会失败并保留实际错误信封。

## 设计边界与扩展

- 套件内置两类负对照来自证检测器不是“只会绿灯”：`swap-mapping-N` 在进程内变异
  读写共用的槽序映射（期望读回全对、物理核对必须报警），`swap-physical-N` 直接交换
  成员文件（期望字节核对抓到、读取规则报 `unrecoverable`）。`tests/test_physical_audit.py`
  还会断言这些负对照的预期行为确实发生。
- 已做过一次源码级变异验证：临时把 `loom/layout.py::locate` 改成相邻数据槽无条件对调后
  运行 `python3 -m audit --out /tmp/audit-mutant`，套件退出码为 1，`rotation-*` 的
  `rot-all-positions-match-contract-bytes` 立即失败并输出
  `adjacent_data_slot_transposition`（而普通写后读、校验方程、校验槽轮换检查仍绿——
  正是本任务要暴露的盲区）；还原源码后全套恢复 92/92 通过。
- 预言机只编码契约公式与本次自选输入；它**不验证** HTTP 序列化/前端（那部分由
  `python3 -m examples.walk all` 的 17 个 HTTP 演练覆盖），两者互补。
- 套件不接触默认状态根 `.loom-local`，所有阵列都在本次运行目录或系统临时目录。
- 新增成员数/块长：改 `audit/runner.py::GEOMETRIES`（需在 `loom.geometry.Geometry`
  允许的 3–6 成员、8–1024 字节内）；新增故障形态：在 `audit/scenarios` 风格的
  `audit/runner.py` 中加场景函数并加入 `run_audit` 的 jobs。
- `audit/contract.py` 被 `tests/test_physical_audit.py::test_oracle_is_independent_of_loom`
  静态约束为不得导入 `loom`，防止预言机退化成“用被验证的映射算期望”。
