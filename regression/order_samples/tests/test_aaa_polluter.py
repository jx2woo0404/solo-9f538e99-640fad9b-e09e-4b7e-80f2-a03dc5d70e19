"""顺序依赖样例：前置用例泄漏进程内状态（本体通过）。"""
from sample_state import mark_polluted, record

NODE_ID = "tests/test_aaa_polluter.py::test_leaks_process_state"


def test_leaks_process_state():
    record(NODE_ID)
    mark_polluted()  # 副作用：没有在清理阶段回滚
    assert True
