"""可选的崩溃注入闸门，用于断点恢复演练。

默认完全不生效：只有设置 LOOM_FAULT_BARRIER 环境变量后，写入通路在对应
检查点才会触发。触发时先把到达阶段写入标记文件并 fsync，再以 SIGKILL 立即
终止本进程，模拟断电/强停，HTTP 调用方因此收不到任何成功回执。

标记文件供演练脚本在进程已死、目录重开之前读取，作为“实际落在哪个阶段”
的独立证据。生产正常启动时不设置这两个变量，所有调用均为空操作。
"""

import json
import os
from pathlib import Path
import signal

BARRIER_VAR = 'LOOM_FAULT_BARRIER'
MARKER_DIR_VAR = 'LOOM_FAULT_MARKER_DIR'

PRE_COMMIT = 'pre_commit'
POST_COMMIT = 'post_commit'
BARRIERS = frozenset({PRE_COMMIT, POST_COMMIT})


def armed_barrier():
    """返回当前武装的检查点名；未武装时返回 None。"""
    name = os.environ.get(BARRIER_VAR)
    return name if name in BARRIERS else None


def crash(barrier, **evidence):
    """在指定检查点强停进程；未武装到该检查点时为空操作。"""
    if armed_barrier() != barrier:
        return
    marker_dir = os.environ.get(MARKER_DIR_VAR)
    if marker_dir:
        directory = Path(marker_dir)
        directory.mkdir(parents=True, exist_ok=True)
        marker = directory / f'{barrier}.json'
        payload = json.dumps(dict(barrier=barrier, pid=os.getpid(), **evidence),
                             ensure_ascii=False, sort_keys=True)
        with marker.open('w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.fsync(os.open(directory, os.O_RDONLY | os.O_DIRECTORY))
    # SIGKILL 不执行解释器清理，最贴近“强停服务”的断电语义。
    os.kill(os.getpid(), signal.SIGKILL)
    raise SystemExit(1)  # 防御性兜底，正常情况下不可达
