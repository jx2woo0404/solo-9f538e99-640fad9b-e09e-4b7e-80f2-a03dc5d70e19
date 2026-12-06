"""顺序依赖样例：前置本体通过但清理阶段报错。"""
import pytest

from sample_state import record

NODE_ID = "tests/test_ccc_teardown_error.py::test_body_passes_teardown_fails"


@pytest.fixture()
def broken_cleanup():
    yield
    raise RuntimeError("样例：前置用例的清理阶段失败")


def test_body_passes_teardown_fails(broken_cleanup):
    record(NODE_ID)
    assert True
