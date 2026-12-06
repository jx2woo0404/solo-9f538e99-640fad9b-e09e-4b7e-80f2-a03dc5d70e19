"""顺序依赖样例的目标：单跑通过；前面若泄漏了状态则本体断言失败。"""
from sample_state import is_polluted, record

NODE_ID = "tests/test_zzz_target.py::test_target_requires_clean_state"


def test_target_requires_clean_state():
    record(NODE_ID)
    # 注意：这里刻意不反向修改状态，失败完全取决于同一进程里是否先跑了
    # 会泄漏状态的前置用例
    assert not is_polluted(), "目标在受污染状态下运行，本体断言失败"
