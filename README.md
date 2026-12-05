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
| GET | `read?start=0&count=3` | 每块十六进制、读取来源、条带版本和块条件 |
| POST | `write`，`start`、`blocks`（每项固定长度的十六进制），可选 `expected`、`conditions` | 一笔原子写入的回执 |
| POST | `offline`、`reattach`、`begin`，`member` | 隔离、归位或开始替换 |
| POST | `scrub`，`first`、`count` | 按范围持久记录巡检证据 |
| GET | `reports` 或 `reports?id=1` | 最新 30 条巡检摘要，或按编号取报告 |
| POST | `repair`，`stripe`、`member` | 尝试恢复一处当前有效代次的坏片 |
| GET | `progress` | 替换代次、当前完成数及待重建条带 |
| POST | `step`，`budget`（1–128） | 本轮完成、阻塞及待处理条带 |
| POST | `activate`，空对象 | 核验当前成员和条带并投用 |
| GET | `events?after=0&limit=20` 或 `events?seq=1` | 指令回执和序号 |
| GET | `inventory` | 当前、历史及未识别文件统计 |

阵列限定 3–6 成员、1–512 条带、8–1024 字节块，单次读写最多 96 块。成员目录位于 `member-media/member-NN/epoch-NNNNNN`。每次逻辑写入会生成新条带版本并保留先前文件。以 `loom.sqlite3` 的当前目录为准；报告和回执分别使用各自的序号。服务面向可信本机操作者，默认仅监听回环地址。

## 按目标块的条件提交

整阵列修订适合单操作者；两名操作者从同一阵列读取后分别改互不相关的块时，整阵列修订会让后提交者无意义地失败。`write` 因此支持按目标块的条件提交：

- `GET read` 的每个块除条带 `version` 外还返回 `condition`：已发布块是 32 位十六进制令牌，从未写过的块为 `null`。同一次读取即为一次条件快照。
- `POST write` 可带 `conditions` 对象，键为本次写入覆盖的每个逻辑块地址，值为读回的条件（`null` 表示该块当时仍是隐式零）。一笔提交可以跨条带；目录在同一个写事务内逐块比对，任一目标块条件已变就整体回滚，其余块也不生效，返回 409 `block_conflict`。
- 冲突详情 `details.conflicts` 是数组，每项含 `lba`、提交时携带的 `expected` 与该地址当前的 `current`，客户端只需重读这些地址即可重建条件后重试。
- 块条件只随前台写入更换：条带令牌每次写入都是新随机值，因此同一目标块即使先从 A 写成 B 再写回 A，旧条件仍会冲突；换盘重建只复制物理片段、不更换块条件，条件可以跨过一次换盘重建；条件持久化在目录中，进程重启后仍然有效。
- 不带 `conditions` 的请求沿用原整阵列修订语义，可选 `expected` 继续按全阵列修订号守卫；二者同时出现时各自独立校验。

## 生产入口演练

```sh
python3 -m compileall -q loom examples
python3 -m examples.walk all
```

`examples.walk` 使用临时介质目录和实际 HTTP 服务。不接触 `.loom-local`。可将 `all` 改为 `read`、`reattach`、`scrub`、`progress`、`step`、`activate`、`restart` 等名字。`restart` 检查两个持同一修订的并发写入只会成功一个，并核对重新打开后的字节与回执；`condwrite` 覆盖不相交块并发、同块冲突、A→B→A 和跨条带原子性；`condrestart` 核对条件跨过换盘重建与进程重启。独立自动化测试套件延期。
