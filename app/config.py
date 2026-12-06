"""运行期配置，全部可由环境变量覆盖，便于容器与测试使用。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 轮次数据（结果分片、事件、状态）的根目录
DATA_DIR = Path(os.getenv("RERUN_DATA_DIR", "/workspace/data"))
# 内置回归用例目录（包含 conftest.py / pytest_rerun_plugin.py）
REGRESSION_DIR = Path(os.getenv("RERUN_REGRESSION_DIR", "/workspace/regression"))
# 子进程中运行 pytest 的解释器；容器内优先用 venv 前缀下的 python，
# 该路径不存在时（如系统 Python 只提供 python3）回退到当前解释器。
_prefix_python = Path(sys.prefix) / "bin" / "python"
PYTHON_BIN = os.getenv("RERUN_PYTHON_BIN") or (
    str(_prefix_python) if _prefix_python.exists() else sys.executable
)

# 清理阶段等待标记的最长时间（秒），超时后该用例按失败处理
TEARDOWN_WAIT_TIMEOUT = float(os.getenv("RERUN_TEARDOWN_WAIT_TIMEOUT", "300"))
# 终止子进程时，SIGTERM 后等待多久升级为 SIGKILL
KILL_GRACE_SECONDS = float(os.getenv("RERUN_KILL_GRACE", "10"))

# 随仓库附带的“顺序依赖”样例套件（独立 pytest ini，不与内置回归冲突）
ORDER_SAMPLES_DIR = Path(
    os.getenv("RERUN_ORDER_SAMPLES_DIR", str(REGRESSION_DIR / "order_samples"))
)
# 顺序排查记录目录：与 rounds/ 平级但独立，不写入任何轮次，不进原轮次报告
ORDER_TRIAGE_DIR = Path(
    os.getenv("RERUN_ORDER_TRIAGE_DIR", str(DATA_DIR / "triage"))
)
# 单次试跑进程的硬上限（秒）：防止无上限 sleep 的用例把排查拖死；
# 总时限更小时以总时限为准。
ORDER_TRIAL_MAX_SECONDS = float(os.getenv("RERUN_ORDER_TRIAL_MAX", "120"))
# 试跑结果里 node id 的真实顺序核对：以插件 item_started 事件为准

ROUND_FILE = "round.json"
EVENTS_FILE = "events.log"
RESULT_SHARD_GLOB = "results-*.jsonl"
COLLECTION_FILE = "all_node_ids.json"
TEARDOWN_WAIT_FLAG = "teardown_wait.flag"
TEARDOWN_RELEASE_FLAG = "teardown_release.flag"
