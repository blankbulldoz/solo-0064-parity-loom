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

阵列限定 3–6 成员、1–512 条带、8–1024 字节块，单次读写最多 96 块。成员目录位于 `member-media/member-NN/epoch-NNNNNN`。每次逻辑写入会生成新条带版本并保留先前文件。以 `loom.sqlite3` 的当前目录为准；报告和回执分别使用各自的序号。服务面向可信本机操作者，默认仅监听回环地址。

## 生产入口演练

```sh
python3 -m compileall -q loom examples
python3 -m examples.walk all
python3 -m examples.recovery
```

`examples.walk` 使用临时介质目录和实际 HTTP 服务。不接触 `.loom-local`。可将 `all` 改为 `read`、`reattach`、`scrub`、`progress`、`step`、`activate`、`restart` 等名字。`restart` 检查两个持同一修订的并发写入只会成功一个，并核对重新打开后的字节与回执。独立自动化测试套件延期。

### 断点恢复强停演练

`examples.recovery` 在全新临时目录中启动真实 HTTP 服务（独立子进程），不导入任何 `loom` 模块做预期计算：条带几何、轮转校验位置、异或方程、摘要和旧/新两代完整物理片段均由演练脚本独立推导。流程覆盖写入路径上两个真实崩溃窗口，各跑一轮：

1. 在临时介质先写两条相邻条带（条带 1、2）的旧值，再准备旧、新两组逻辑输入与预期；
2. 让真实服务提交一笔同时部分覆盖两条带的写入（LBA 3–6）；
3. `pre_commit` 窗口：首条带新代片段已原子落盘、目录事务尚未提交时强停；
4. `post_commit` 窗口：目录事务（含新指针与回执）已提交、HTTP 成功应答尚未发出时强停；
5. 每次强停后先在进程已死、目录未重开的状态下取证（闸门标记、修订、回执、物理孤儿片），再从同一目录重开，复核整段字节与回执，并隔离一个承载已改块的成员强制走异或重建再读，避免健康直读掩盖混代。

崩溃注入由 `loom/faultgate.py` 提供，**默认完全关闭**，仅当设置 `LOOM_FAULT_BARRIER=pre_commit|post_commit` 时才在对应检查点以 `SIGKILL` 终止进程；正常启动不设置该变量，写入路径行为不变。演练任一混代、异或、摘要、修订时序或回执不符都会以非零状态退出并逐条列出不符项，`--self-fail` 可单独验证失败路径本身有效。
