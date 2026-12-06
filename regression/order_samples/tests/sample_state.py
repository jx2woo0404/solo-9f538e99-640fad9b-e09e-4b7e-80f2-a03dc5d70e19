"""顺序依赖样例：被多个用例共享的进程内状态。

仅在同一个 pytest 进程内有效，因此只有把“前置”和“目标”放在同一次试跑
（同一进程、按序执行）时才会互相影响；单跑目标时状态是干净的。
"""
from __future__ import annotations

import os

_FLAG = "ORDER_SAMPLE_POLLUTED"
_ORDER = "ORDER_SAMPLE_EXECUTION_LOG"


def mark_polluted() -> None:
    os.environ[_FLAG] = "1"


def clear_polluted() -> None:
    os.environ.pop(_FLAG, None)


def is_polluted() -> bool:
    return os.environ.get(_FLAG) == "1"


def record(node_id: str) -> None:
    """记录实际执行顺序（可选观测，排查以 pytest 插件事件为准）。"""
    os.environ[_ORDER] = os.environ.get(_ORDER, "") + node_id + "\n"


def execution_log() -> list[str]:
    return [line for line in os.environ.get(_ORDER, "").splitlines() if line]
