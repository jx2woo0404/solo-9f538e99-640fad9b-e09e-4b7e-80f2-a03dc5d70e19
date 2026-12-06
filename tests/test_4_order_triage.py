"""顺序依赖排查的端到端自测（真实启动 pytest 子进程）。"""
from __future__ import annotations

import os
import time

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.runner import Runner
from app.store import RoundStore

SAMPLES_DIR = str(config.ORDER_SAMPLES_DIR / "tests")

# canonical node id（相对样例目录）；接口也接受带样例目录的绝对路径写法
TARGET = "tests/test_zzz_target.py::test_target_requires_clean_state"
POLLUTER = "tests/test_aaa_polluter.py::test_leaks_process_state"
HARMLESS = "tests/test_bbb_harmless.py::test_uses_state_but_cleans_up"
BROKEN_TEARDOWN = "tests/test_ccc_teardown_error.py::test_body_passes_teardown_fails"
SLOW = "tests/test_ddd_slow.py::test_slow_prerequisite"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _rounds_payload(round_ids: list[str]) -> list[dict]:
    """记录轮次摘要，用于断言排查没有新增/改动轮次。"""
    store = RoundStore(config.DATA_DIR)
    payload = []
    for rid in round_ids:
        snap = store.load_round(rid)
        payload.append(
            {
                "round_id": rid,
                "state": snap["state"],
                "total": snap.get("total", 0),
                "process_count": snap.get("process_count", 0),
                "rerun_node_ids": snap.get("rerun_node_ids", []),
                "abort_requested": snap.get("abort_requested", False),
                "result_count": len(store.merged_results(rid)),
                "collection": store.load_collection(rid),
            }
        )
    return payload


def test_invalid_requests_are_rejected_by_schema() -> None:
    with TestClient(app) as client:
        # 可疑前置必须 1～6 个
        assert (
            client.post(
                "/api/triage/order",
                json={"target_node_id": TARGET, "candidate_node_ids": [], "timeout_seconds": 10},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/triage/order",
                json={
                    "target_node_id": TARGET,
                    "candidate_node_ids": [f"tests/x.py::t{i}" for i in range(7)],
                    "timeout_seconds": 10,
                },
            ).status_code
            == 422
        )
        # 重复候选、目标混入候选、空白目标、非正时限都拒绝
        assert (
            client.post(
                "/api/triage/order",
                json={
                    "target_node_id": TARGET,
                    "candidate_node_ids": [POLLUTER, POLLUTER],
                    "timeout_seconds": 10,
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/triage/order",
                json={
                    "target_node_id": TARGET,
                    "candidate_node_ids": [TARGET],
                    "timeout_seconds": 10,
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/triage/order",
                json={
                    "target_node_id": "  ",
                    "candidate_node_ids": [POLLUTER],
                    "timeout_seconds": 10,
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/triage/order",
                json={
                    "target_node_id": TARGET,
                    "candidate_node_ids": [POLLUTER],
                    "timeout_seconds": 0,
                },
            ).status_code
            == 422
        )


def test_absolute_sample_path_is_accepted() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/triage/order",
            json={
                "target_node_id": f"{SAMPLES_DIR}/test_zzz_target.py::test_target_requires_clean_state",
                "candidate_node_ids": [
                    f"{SAMPLES_DIR}/test_aaa_polluter.py::test_leaks_process_state"
                ],
                "timeout_seconds": 30,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["verdict"] == "reproduced"
        assert body["target_node_id"] == TARGET  # 回显为 canonical 形式
        assert (
            body["reproduction"]["prerequisite_node_id"] == POLLUTER
        )


def _rounds_endpoint_payload(client: TestClient) -> list[dict]:
    return client.get("/api/rounds").json()["rounds"]


def _project_summary(rounds: list[dict]) -> list[dict]:
    keys = (
        "round_id",
        "state",
        "total",
        "finalized",
        "counts",
        "process_count",
    )
    return [{k: item.get(k) for k in keys} for item in rounds]


def test_reproduces_first_culprit_only() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/triage/order",
            json={
                "target_node_id": TARGET,
                "candidate_node_ids": [HARMLESS, POLLUTER, SLOW],
                "timeout_seconds": 60,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

        # 找到一对即结束：只跑了目标 + 与 HARMLESS 的配对 + 与 POLLUTER 的配对
        assert body["verdict"] == "reproduced"
        assert body["stopped_early"] is True
        assert body["reproduction"]["prerequisite_node_id"] == POLLUTER
        assert body["reproduction"]["target_node_id"] == TARGET
        assert (
            body["reproduction"]["prerequisite_result"]["outcome"] == "passed"
        )
        assert body["reproduction"]["target_result"]["outcome"] == "failed"
        assert (
            body["reproduction"]["target_result"]["failure_phase"] == "call"
        )

        # 实跑顺序：单跑目标 → 前置HARMLESS+目标 → 前置POLLUTER+目标
        assert body["baseline_run"]["actual_execution_order"] == [TARGET]
        assert body["baseline_run"]["status"] == "target_passed"
        pair_orders = [run["actual_execution_order"] for run in body["pair_runs"]]
        assert pair_orders == [[HARMLESS, TARGET], [POLLUTER, TARGET]]
        pair_status = [run["status"] for run in body["pair_runs"]]
        assert pair_status == ["excluded", "reproduced"]

        # 每次试跑都是新的进程（pid 互不相同、exit code 正常、未被 kill）
        pids = [run["pid"] for run in body["runs"]]
        assert len(set(pids)) == len(pids)
        assert all(run["normal_exit"] for run in body["runs"])
        assert all(run["exit_code"] in (0, 1) for run in body["runs"])
        assert all(not run["killed"] for run in body["runs"])

        # 子进程启动数：1 个收集 + 1 次单跑 + 2 次配对 + 1 次样例查询
        # （GET /api/triage/samples 不在本请求内，故为 4）
        assert body["processes_started"] == 4
        assert body["collect_only_processes_started"] == 1
        assert body["trial_processes_started"] == 3
        assert body["live_children_at_end"] == []


def test_timeout_reaps_children_and_reports_insufficient() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/triage/order",
            json={
                "target_node_id": TARGET,
                "candidate_node_ids": [HARMLESS, SLOW],
                "timeout_seconds": 2.5,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

        # 目标单跑通过；HARMLESS 配对可排除；SLOW 配对必然拖过总时限
        assert body["deadline_exhausted"] is True
        assert body["verdict"] == "insufficient_evidence"
        assert body["excluded_candidate_node_ids"] == [HARMLESS]
        assert body["not_attempted_candidate_node_ids"] == []
        assert body["insufficient_evidence_candidate_node_ids"] == [SLOW]

        slow_run = body["pair_runs"][-1]
        assert slow_run["requested_order"] == [SLOW, TARGET]
        assert slow_run["timed_out"] is True
        assert slow_run["killed"] is True
        assert slow_run["normal_exit"] is False

        # 本次启动的全部子进程都已回收，没有残留
        assert body["live_children_at_end"] == []
        assert body["reaped_processes"] == body["processes_started"]
        assert all(_pid_alive(pid) is False for pid in [c["pid"] for c in body["children"]])


def test_target_must_pass_alone_before_pairing() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/triage/order",
            json={
                "target_node_id": BROKEN_TEARDOWN,
                "candidate_node_ids": [POLLUTER],
                "timeout_seconds": 30,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        # 目标单跑是“清理阶段失败”，不是通过：不进入配对
        assert body["verdict"] == "target_did_not_pass_alone"
        assert body["baseline_run"]["status"] == "target_not_passed"
        assert body["pair_runs"] == []
        assert body["not_attempted_candidate_node_ids"] == [POLLUTER]
        assert body["trial_processes_started"] == 1


def test_unknown_node_id_is_rejected() -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/triage/order",
            json={
                "target_node_id": "tests/no_such_file.py::nope",
                "candidate_node_ids": [POLLUTER],
                "timeout_seconds": 10,
            },
        )
        assert resp.status_code == 422
        assert "不在样例套件中" in resp.json()["detail"]


def test_samples_endpoint_lists_suite() -> None:
    with TestClient(app) as client:
        body = client.get("/api/triage/samples").json()
        assert body["timed_out"] is False
        assert len(body["node_ids"]) == 5
        assert TARGET in body["node_ids"]
        assert body["live_children_at_end"] == []


def test_triage_does_not_touch_round_reports() -> None:
    round_store = RoundStore(config.DATA_DIR)
    before_ids = round_store.list_rounds()
    before_states = _rounds_payload(before_ids)
    latest_before = round_store.latest_round_id()
    with TestClient(app) as client:
        client.post(
            "/api/triage/order",
            json={
                "target_node_id": TARGET,
                "candidate_node_ids": [POLLUTER],
                "timeout_seconds": 30,
            },
        )
        # 排查过程没有新增轮次，也没有改动任何轮次的落盘状态
        # （结局分片、进程计数、补跑项都不受排查影响）
        assert round_store.list_rounds() == before_ids
        assert round_store.latest_round_id() == latest_before
        assert _rounds_payload(before_ids) == before_states

    # 排查记录单独落盘，不位于 rounds/ 下
    triage_root = config.ORDER_TRIAGE_DIR
    assert triage_root.exists()
    records = list(triage_root.glob("triage-*/triage.json"))
    assert records, "应至少有一条排查记录"
    assert not (triage_root / "rounds").exists()


def test_running_real_round_is_unaffected_by_triage() -> None:
    """排查与正常轮次可以同时进行：排查不依赖、也不改动轮次状态。"""
    round_store = RoundStore(config.DATA_DIR)
    rid = round_store.create_round("round-sentinel")["round_id"]
    round_store.save_collection(rid, [])
    meta = round_store.load_round(rid)
    meta["state"] = "completed"
    round_store.save_round(rid, meta)
    runner = Runner(round_store)
    runner.recover_on_startup()

    with TestClient(app) as client:
        client.post("/api/triage/order", json={
            "target_node_id": TARGET,
            "candidate_node_ids": [POLLUTER],
            "timeout_seconds": 30,
        })
        snap = client.get(f"/api/rounds/{rid}/status").json()
        assert snap["state"] == "completed"
        assert snap["total"] == 0
        assert snap["results"] == []
        assert snap["process_count"] == 0
