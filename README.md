# 栅衡 · 校验条带工作台

栅衡是一个本机运行的块阵列值守演练台。条带矩阵展示逻辑块和轮转校验槽。可以读取实际块字节、巡检成员目录、隔离成员，以及分批重建和投用替换介质。页面和 HTTP API 共用 Python 存储实现。

## 启动

需要 Python 3.11+、包含 SQLite 的标准库、支持目录同步的本地 macOS 或 Linux 文件系统，以及现代浏览器。没有第三方 Python 包或前端构建依赖。

```sh
python3 -m loom --demo --port 8724
```

浏览器打开 `http://127.0.0.1:8724/`。演示阵列由 4 个成员、16 个条带和 16 字节块组成，首次启动填入 5 个条带。默认状态根 `.loom-local` 可用 `--root` 替换。以下命令创建 5 成员、20 条带、32 字节块的空阵列；再次打开可省略 `--create`。

```sh
python3 -m loom --root /tmp/loom-five --create 5 20 32 --port 8725
```

建议先读逻辑块 0–2，再隔离成员 1 并重读，观察第一块来自校验重建。完成一次降级写之后，复验归位会发现原介质缺件。可选择换盘、分批完成重建，最后校验并投用。

## 接口

以下路径均位于 `/loom-api/`。POST 使用 JSON 对象。可选 `expected` 是全阵列修订号。

| 方法 | 路径及输入 | 结果 |
| --- | --- | --- |
| GET | `orient` | 几何、修订、成员状态和逻辑容量 |
| GET | `map?first=0&count=7` | 条带、版本、成员角色和逻辑地址 |
| GET | `stripe?index=0` | 单条带片段状态及摘要 |
| GET | `read?start=0&count=3` | 每块十六进制、读取来源、条带版本 |
| POST | `write`，`start`、`blocks`（每项固定长度的十六进制） | 一笔原子写入的回执 |
| POST | `offline`、`reattach`、`begin`，`member` | 隔离、归位或开始替换 |
| POST | `scrub`，`first`、`count` | 按范围持久记录巡检证据 |
| GET | `reports` 或 `reports?id=1` | 最新 30 条巡检摘要，或按编号取报告 |
| POST | `repair`，`stripe`、`member` | 尝试恢复一处当前有效代次的坏片 |
| GET | `progress` | 替换代次、当前完成数及待重建条带 |
| POST | `step`，`budget`（1–128） | 本轮完成、阻塞及待处理条带 |
| POST | `activate`，空对象 | 核验当前成员和条带并投用 |
| GET | `events?after=0&limit=20` 或 `events?seq=1` | 指令回执和序号 |
| GET | `inventory` | 当前、历史及未识别文件统计 |
| POST | `borrow/attach`，`source`、`stripe`、`address?`、`label?` | 挂载自带目录的只读外部介质，建立借片会话与候选队列 |
| POST | `borrow/scan`，`session`、`budget`（1–128）、`stop_on_match?` | 按候选读取额度逐次推进，返回判定、游标与卡住槽 |
| POST | `borrow/rejudge`，`session` | 目标发布新条带版本后，已有证据按新 token 与摘要重判 |
| POST | `borrow/adopt`，`session`、`candidate` | 借用命中片并验证其余缺片的异或恢复 |
| POST | `borrow/apply`，`session` | 写回借片与推导片、记回执并封存可复核采用记录 |
| POST | `borrow/verify`，`session` | 重算证据副本、源片、目标摘要与异或方程 |
| GET | `borrow/state?session=`、`borrow/sessions`、`borrow/record?session=` | 续跑进度、会话清单与采用记录 |

阵列限定 3–6 成员、1–512 条带、8–1024 字节块，单次读写最多 96 块。成员目录位于 `member-media/member-NN/epoch-NNNNNN`。每次逻辑写入会生成新条带版本并保留先前文件。以 `loom.sqlite3` 的当前目录为准；报告和回执分别使用各自的序号。服务面向可信本机操作者，默认仅监听回环地址。

## 生产入口演练

```sh
python3 -m compileall -q loom examples
python3 -m examples.walk all
```

`examples.walk` 使用临时介质目录和实际 HTTP 服务。不接触 `.loom-local`。可将 `all` 改为 `read`、`reattach`、`scrub`、`progress`、`step`、`activate`、`restart` 等名字。`restart` 检查两个持同一修订的并发写入只会成功一个，并核对重新打开后的字节与回执。独立自动化测试套件延期。

## 借片恢复（只读离线介质 → 双缺片目标）

当目标条带同时丢失两个有效片段时，现役单异或校验只剩一个方程，无法独自求出两个未知片。借片工作流从一份**拆下的、自带栅衡目录的只读演练介质**（成员数可以不同，块大小必须相同）按操作者给定的候选读取额度逐次检索同一逻辑地址的历史字节，用目标目录保存的各槽摘要判定候选，借到一片后再用异或方程验证其余缺片。

```sh
# 完整示范：三成员源介质（32B 块）→ 五成员目标 stripe 0 双缺片 [3,4]
python3 -m examples.borrow_demo                 # 产物留在 ./.loom-borrow-demo（已 gitignore）
python3 -m examples.walk borrow                 # 临时目录内的同一条断言化演练
python3 -m examples.borrow_demo --verify-record \
  ./.loom-borrow-demo/target/borrow/records/adoption-latest.json
```

示范脚本自动演出规定节拍：第一批额度 2 先读到**同址旧版本内容**与一个同长候选，额度花完后进度落盘并报告卡住槽 3、4；暂停期间目标发布新条带版本，续扫时已有判定只凭指纹按新版本重判；随后读到**同样长但无关的片**（异址、摘要不符），第三批读到**与目标当前槽摘要相符的片**（源 `member-00/epoch-000000/00001-<token>.blk`，对应源逻辑地址 2）；借片后算出槽 4 的异或恢复值并与目录摘要一致；写回两片后条带探针转 `sound`、逻辑读回原字节，封存采用记录。脚本还包含一个反向场景：新版本改写了锚点内容时，已借证据被判定失效、`apply` 返回 409 `borrow_evidence_stale`，会话保留并继续列出卡住槽。

HTTP 入口（均在 `/loom-api/` 下，会话号形如 `bs-<12hex>`，进度持久化于 `<目标根>/borrow/sessions/`）：

| 方法 | 路径及输入 | 结果 |
| --- | --- | --- |
| POST | `borrow/attach`，`source`（源介质根）、`stripe`、`address`（可省略，取缺失数据槽地址）、`label` | 建立会话与确定性候选队列（源目录写入谱系 + 磁盘补扫），返回卡住槽 |
| POST | `borrow/scan`，`session`、`budget`（1–128 次候选读取）、`stop_on_match` | 推进游标并逐片判定；额度用尽保留 `paused_quota` 与可续跑游标 |
| POST | `borrow/rejudge`，`session` | 目标版本变化后对已有证据按当前 token/摘要重新判断 |
| POST | `borrow/adopt`，`session`、`candidate`（队列序号） | 只读复读源片、复制证据到目标 `borrow/evidence/`，验证其余缺片的异或恢复 |
| POST | `borrow/apply`，`session` | 把借片与校验推导片原子写回目标当前版本，追加 `borrow_adopt` 回执，封存采用记录 |
| POST | `borrow/verify`，`session` | 重算证据副本、源片段、目标摘要与异或方程 |
| GET | `borrow/state?session=`、`borrow/sessions`、`borrow/record?session=` | 续跑状态、会话清单与封存记录 |

源介质全程只读：目录库以 SQLite `immutable=1`（有未清理 WAL 时 `mode=ro`）打开，片段以 `O_RDONLY` 读取，模块没有任何源根写路径；示范还会把源树置为 `0444/0555` 并比对前后全量文件指纹清单。采用记录 `borrow/records/<session>.adoption.json`（及 `adoption-latest.json`）写明介质标签与根、目录路径、成员/代次/条带/版本 token/文件路径/ sha256、目标槽与版本绑定、余片验证、写回路径与回执序号，可用上面的 `--verify-record` 独立复核。浏览器工作台新增“借片恢复 · 只读演练介质”面板，复用同一组 API。
