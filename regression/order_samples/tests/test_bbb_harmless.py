"""顺序依赖样例：前置用例同样用共享状态，但清理阶段恢复正常。"""
import pytest

from sample_state import clear_polluted, record

NODE_ID = "tests/test_bbb_harmless.py::test_uses_state_but_cleans_up"


@pytest.fixture()
def touched_state():
    record(NODE_ID)
    yield
    clear_polluted()


def test_uses_state_but_cleans_up(touched_state):
    assert True
