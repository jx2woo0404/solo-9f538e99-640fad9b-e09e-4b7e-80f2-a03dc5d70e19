"""顺序依赖排查接口的请求/响应模型。"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class OrderTriageRequest(BaseModel):
    target_node_id: Annotated[
        str, Field(description="目标用例的 pytest node id，例如 tests/test_zzz_target.py::test_target_requires_clean_state")
    ]
    candidate_node_ids: Annotated[
        list[str],
        Field(
            min_length=1,
            max_length=6,
            description="可疑前置用例的 node id，1～6 个，按给定顺序逐个配对试跑",
        ),
    ]
    timeout_seconds: Annotated[
        float,
        Field(
            gt=0,
            description="整次排查的总时限（秒），包含收集、单跑与全部配对试跑；用尽时立即回收子进程",
        ),
    ]

    @field_validator("target_node_id")
    @classmethod
    def _target_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("target_node_id 不能为空")
        return value

    @field_validator("candidate_node_ids")
    @classmethod
    def _clean_candidates(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("candidate_node_ids 不能包含空值")
        duplicates = {value for value in cleaned if cleaned.count(value) > 1}
        if duplicates:
            raise ValueError(
                "candidate_node_ids 存在重复：" + ", ".join(sorted(duplicates))
            )
        return cleaned

    @model_validator(mode="after")
    def _target_not_in_candidates(self) -> "OrderTriageRequest":
        if self.target_node_id in self.candidate_node_ids:
            raise ValueError("target_node_id 不能同时出现在 candidate_node_ids 中")
        return self


class TrialRunOut(BaseModel):
    run_id: str
    kind: Literal["single", "pair"]
    prerequisite_node_id: str | None = None
    requested_order: list[str]
    actual_execution_order: list[str]
    process_seq: int
    pid: int
    exit_code: int | None
    normal_exit: bool
    timed_out: bool
    timeout_reason: Literal["deadline", "per_trial"] | None = None
    killed: bool
    duration_seconds: float
    status: str
    results: list[dict[str, Any]]
    log_file: str


class OrderTriageResponse(BaseModel):
    triage_id: str
    target_node_id: str
    candidate_node_ids: list[str]
    timeout_seconds: float
    started_at: str
    finished_at: str
    elapsed_seconds: float
    verdict: Literal[
        "reproduced",
        "excluded",
        "insufficient_evidence",
        "target_did_not_pass_alone",
    ]
    summary: str
    reproduced: bool
    reproduction: dict[str, Any] | None
    excluded_candidate_node_ids: list[str]
    insufficient_evidence_candidate_node_ids: list[str]
    not_attempted_candidate_node_ids: list[str]
    stopped_early: bool
    deadline_exhausted: bool
    partial_trial: bool
    collect: dict[str, Any]
    baseline_run: TrialRunOut | None
    pair_runs: list[TrialRunOut]
    pairs: list[dict[str, Any]]
    runs: list[TrialRunOut]
    process_count_note: str = (
        "processes_started 为本次排查实际启动的 pytest 子进程总数"
        "（含 1 个收集进程）；这些进程不属于任何测试轮次，"
        "排查记录写在 DATA_DIR/triage/ 下，不会写入任何原轮次报告。"
    )
    processes_started: int
    trial_processes_started: int
    collect_only_processes_started: int
    killed_processes: int
    reaped_processes: int
    live_children_at_end: list[int]
    children: list[dict[str, Any]]
    triage_dir: str
    record_file: str


class SampleCollectResponse(BaseModel):
    samples_dir: str
    node_ids: list[str]
    timed_out: bool
    exit_code: int | None
    error: str | None
    live_children_at_end: list[int]
