"""顺序依赖样例：故意变慢的前置，用于验证排查时限与子进程回收。"""
import time

from sample_state import record

NODE_ID = "tests/test_ddd_slow.py::test_slow_prerequisite"
SLEEP_SECONDS = 6.0


def test_slow_prerequisite():
    record(NODE_ID)
    time.sleep(SLEEP_SECONDS)
    assert True
