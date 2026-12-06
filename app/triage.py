"""顺序依赖排查：先单跑目标，再逐个“前置 + 目标”配对复跑。

约束（与 API 文档一致）：
- 每次试跑都启动**全新的 pytest 进程**，不复用上一轮的进程；
- 配对试跑严格按“前置 → 目标”的 node id 顺序传参，并从插件事件核对实际
  执行顺序；
- 只有配对进程正常结束、两条用例都完成清理并定稿、前置 passed、目标在
  teardown 之后被判为 ``failure_phase=call``（本体失败），才认定复现；
- 找到第一对复现即结束（提前结束）；
- 整次排查带总时限；时限用尽或提前结束都会回收本次启动的全部子进程；
- 排查数据写到独立的 ``DATA_DIR/triage`` 目录，不创建、不修改任何测试轮次，
  因此不会进入原轮次报告。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config
from .store import atomic_write_json


class OrderTriageInputError(Exception):
    """请求中的 node id 无法在样例套件中收集到，或参数本身不合法。"""


# 试跑状态（写入返回体，便于机读）
STATUS_TARGET_PASSED = "target_passed"
STATUS_TARGET_NOT_PASSED = "target_not_passed"
STATUS_REPRODUCED = "reproduced"
STATUS_EXCLUDED = "excluded"
STATUS_PREREQ_NOT_PASSED = "prereq_not_passed"
STATUS_TARGET_FAILED_NON_BODY = "target_failed_non_body"
STATUS_TIMED_OUT = "timed_out"
STATUS_ABNORMAL_EXIT = "abnormal_exit"
STATUS_ORDER_MISMATCH = "order_mismatch"
STATUS_MISSING_RESULT = "missing_result"

# pytest 退出码 0（全部通过）与 1（有用例失败）都表示进程正常结束；
# 2/3/4/5 属于中断、内部错误、用法错误或未收集到用例。
_NORMAL_EXIT_CODES = {0, 1}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    items: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            # 进程被杀时可能留下半行，忽略即可
            continue
        if isinstance(value, dict):
            items.append(value)
    return items


def _subprocess_env() -> dict[str, str]:
    """隔离 pytest 试跑进程的环境：去掉会影响参数/插件的外部注入。"""
    env = dict(os.environ)
    for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(config.REGRESSION_DIR), env.get("PYTHONPATH", "")]
    )
    return env


def _normalize_node_id(node_id: str, samples_dir: Path) -> str:
    """接受相对样例目录的 canonical node id，也接受带样例目录的绝对路径。"""
    value = node_id.strip()
    roots = {str(samples_dir), str(samples_dir.resolve())}
    for root in roots:
        root = root.rstrip("/") + "/"
        if value.startswith(root):
            value = value[len(root) :]
            break
    else:
        if value.startswith("./"):
            value = value[2:]
    return value


class _ChildTracker:
    """记录并保证回收本次排查启动的所有 pytest 子进程。"""

    def __init__(self) -> None:
        self.children: list[dict[str, Any]] = []

    def spawn(
        self,
        purpose: str,
        cmd: list[str],
        cwd: Path,
        log_path: Path,
    ) -> dict[str, Any]:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fh = log_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=_subprocess_env(),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # 独立进程组，超时可整组回收
        )
        child = {
            "purpose": purpose,
            "pid": proc.pid,
            "proc": proc,
            "log_fh": log_fh,
            "log_file": str(log_path),
            "killed": False,
            "timed_out": False,
            "timeout_reason": None,
            "reaped": False,
        }
        self.children.append(child)
        return child

    @staticmethod
    def _group_alive(proc: subprocess.Popen) -> bool:
        try:
            os.killpg(os.getpgid(proc.pid), 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @classmethod
    def _terminate_group(cls, proc: subprocess.Popen) -> bool:
        """SIGTERM 整组，宽限期后 SIGKILL；返回是否向进程组发送过信号。

        pytest 子进程自身可能已退出、但进程组里还留有孙进程（插件、conftest
        拉起的子进程），因此判断依据是“进程组是否仍有存活成员”，不只看
        leader 的 poll()。
        """
        if not cls._group_alive(proc):
            return False
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=config.KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        if not cls._group_alive(proc):
            return True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=config.KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        return True

    def wait(self, child: dict[str, Any], deadline: float) -> None:
        """等待子进程结束；超过总时限或单次试跑上限则终止整组并回收。"""
        proc: subprocess.Popen = child["proc"]
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            # 调用方本应在启动前检查；这里仍然兜底回收
            child["timed_out"] = True
            child["timeout_reason"] = "deadline"
            child["killed"] = self._terminate_group(proc)
        else:
            per_trial_limit = config.ORDER_TRIAL_MAX_SECONDS
            limit = min(remaining, per_trial_limit)
            try:
                proc.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                # 以“本次试跑是否已用光总时限”判断：limit 取了总时限且总时限
                # 已到，才算总时限用尽；否则是单次试跑上限（ORDER_TRIAL_MAX）
                child["timeout_reason"] = (
                    "per_trial" if time.monotonic() + 0.01 < deadline else "deadline"
                )
                child["timed_out"] = True
                child["killed"] = self._terminate_group(proc)
            else:
                # 主进程正常退出后，若组内仍有残留孙进程（例如用例偷偷 fork），
                # 也一并回收，保证“时限用尽/结束”时不留下本次启动的子进程
                if self._group_alive(proc):
                    child["killed"] = self._terminate_group(proc)
        # 容器里可能有孙进程仍持有日志句柄；必须在回收进程组之后再关闭
        child["reaped"] = proc.poll() is not None
        try:
            child["log_fh"].close()
        except Exception:
            pass

    def reap_all(self) -> None:
        for child in self.children:
            proc: subprocess.Popen = child["proc"]
            if self._group_alive(proc) or proc.poll() is None:
                child["killed"] = self._terminate_group(proc) or child["killed"]
            child["reaped"] = proc.poll() is not None
            try:
                child["log_fh"].close()
            except Exception:
                pass

    def live_pids(self) -> list[int]:
        return [
            int(c["pid"])
            for c in self.children
            if c["proc"].poll() is None or self._group_alive(c["proc"])
        ]

    def public_records(self) -> list[dict[str, Any]]:
        records = []
        for child in self.children:
            proc: subprocess.Popen = child["proc"]
            records.append(
                {
                    "purpose": child["purpose"],
                    "pid": child["pid"],
                    "exit_code": proc.poll(),
                    "timed_out": child["timed_out"],
                    "timeout_reason": child["timeout_reason"],
                    "killed": child["killed"],
                    "reaped": child["reaped"],
                    "log_file": child["log_file"],
                }
            )
        return records


class OrderTriage:
    def __init__(
        self,
        samples_dir: Path | None = None,
        output_root: Path | None = None,
        python_bin: str | None = None,
    ) -> None:
        self.samples_dir = samples_dir or config.ORDER_SAMPLES_DIR
        self.output_root = output_root or config.ORDER_TRIAGE_DIR
        self.python_bin = str(python_bin or config.PYTHON_BIN)

    # ---------------- 收集 ----------------
    def _collect(
        self, deadline: float, tracker: _ChildTracker, triage_dir: Path
    ) -> dict[str, Any]:
        log_path = triage_dir / "collect.log"
        cmd = [
            self.python_bin,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
        ]
        if time.monotonic() >= deadline:
            return {
                "attempted": False,
                "node_ids": [],
                "timed_out": True,
                "exit_code": None,
                "error": "总时限已用尽，未能收集用例",
            }
        child = tracker.spawn("collect", cmd, self.samples_dir, log_path)
        tracker.wait(child, deadline)
        proc: subprocess.Popen = child["proc"]
        exit_code = proc.poll()
        node_ids: list[str] = []
        if not child["timed_out"] and exit_code == 0:
            node_ids = self._parse_collected(log_path)
        return {
            "attempted": True,
            "timed_out": child["timed_out"],
            "killed": child["killed"],
            "exit_code": exit_code,
            "node_ids": node_ids,
            "log_file": str(log_path),
            "error": None
            if node_ids
            else ("收集超时" if child["timed_out"] else "收集失败或没有用例"),
        }

    @staticmethod
    def _parse_collected(log_path: Path) -> list[str]:
        node_ids: list[str] = []
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines:
            line = line.strip()
            if "::" in line and not line.startswith(("=", "-", "E ", "W ")):
                node_ids.append(line)
        seen: set[str] = set()
        return [n for n in node_ids if not (n in seen or seen.add(n))]

    # ---------------- 试跑 ----------------
    def _run_trial(
        self,
        *,
        run_id: str,
        kind: str,
        requested_order: list[str],
        prerequisite: str | None,
        process_seq: int,
        deadline: float,
        tracker: _ChildTracker,
        triage_dir: Path,
    ) -> dict[str, Any]:
        run_dir = triage_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_dir / "pytest.log"
        cmd = [
            self.python_bin,
            "-m",
            "pytest",
            "-p",
            "pytest_rerun_plugin",
            f"--round-dir={run_dir}",
            f"--process-seq={process_seq}",
            "-q",
            "-p",
            "no:cacheprovider",
            *[
                f"{self.samples_dir}/{node_id}"
                for node_id in requested_order
            ],
        ]
        started = time.monotonic()
        child = tracker.spawn("trial", cmd, self.samples_dir, log_path)
        tracker.wait(child, deadline)
        duration = round(time.monotonic() - started, 4)
        proc: subprocess.Popen = child["proc"]
        exit_code = proc.poll()

        events = _read_jsonl(run_dir / "events.log")
        results = _read_jsonl(run_dir / f"results-{process_seq}.jsonl")
        result_map: dict[str, dict[str, Any]] = {}
        for item in results:
            nid = item.get("node_id")
            if isinstance(nid, str):
                result_map[nid] = item
        actual_order = [
            event["node_id"]
            for event in events
            if event.get("event") == "item_started"
            and isinstance(event.get("node_id"), str)
        ]
        finalized = sorted(result_map)

        status = self._classify(
            kind=kind,
            requested_order=requested_order,
            actual_order=actual_order,
            result_map=result_map,
            timed_out=child["timed_out"],
            exit_code=exit_code,
            killed=child["killed"],
        )
        return {
            "run_id": run_id,
            "kind": kind,
            "prerequisite_node_id": prerequisite,
            "requested_order": requested_order,
            "actual_execution_order": actual_order,
            "process_seq": process_seq,
            "pid": child["pid"],
            "exit_code": exit_code,
            "normal_exit": (
                exit_code in _NORMAL_EXIT_CODES and not child["timed_out"]
            ),
            "timed_out": child["timed_out"],
            "timeout_reason": child["timeout_reason"],
            "killed": child["killed"],
            "duration_seconds": duration,
            "status": status,
            "results": [result_map[n] for n in sorted(result_map)],
            "finalized_node_ids": finalized,
            "log_file": str(log_path),
        }

    @staticmethod
    def _classify(
        *,
        kind: str,
        requested_order: list[str],
        actual_order: list[str],
        result_map: dict[str, dict[str, Any]],
        timed_out: bool,
        exit_code: int | None,
        killed: bool,
    ) -> str:
        if timed_out:
            return STATUS_TIMED_OUT
        if exit_code not in _NORMAL_EXIT_CODES:
            return STATUS_ABNORMAL_EXIT
        if actual_order != requested_order:
            return STATUS_ORDER_MISMATCH
        if any(nid not in result_map for nid in requested_order):
            return STATUS_MISSING_RESULT

        if kind == "single":
            target = requested_order[0]
            return (
                STATUS_TARGET_PASSED
                if result_map[target].get("outcome") == "passed"
                else STATUS_TARGET_NOT_PASSED
            )

        prereq, target = requested_order
        prereq_result = result_map[prereq]
        target_result = result_map[target]
        if prereq_result.get("outcome") != "passed":
            return STATUS_PREREQ_NOT_PASSED
        if target_result.get("outcome") == "passed":
            return STATUS_EXCLUDED
        if (
            target_result.get("outcome") == "failed"
            and target_result.get("failure_phase") == "call"
        ):
            return STATUS_REPRODUCED
        # 例如目标清理阶段报错：不是“本体失败”，不能算复现
        return STATUS_TARGET_FAILED_NON_BODY

    # ---------------- 总流程 ----------------
    def run(
        self,
        *,
        target_node_id: str,
        candidate_node_ids: list[str],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        # node id 统一成相对样例目录的 canonical 形式（接口也接受绝对路径）
        target_node_id = _normalize_node_id(target_node_id, self.samples_dir)
        candidate_node_ids = [
            _normalize_node_id(nid, self.samples_dir) for nid in candidate_node_ids
        ]
        started_at = _now_iso()
        started = time.monotonic()
        deadline = started + float(timeout_seconds)
        triage_id = (
            "triage-"
            + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")[:-3]
            + "-"
            + uuid.uuid4().hex[:8]
        )
        triage_dir = self.output_root / triage_id
        triage_dir.mkdir(parents=True, exist_ok=True)
        tracker = _ChildTracker()

        runs: list[dict[str, Any]] = []
        pair_records: list[dict[str, Any]] = []
        reproduction: dict[str, Any] | None = None
        verdict = "insufficient_evidence"
        summary = ""
        deadline_exhausted = False
        disposed = False
        partial_trial = False
        collect_info: dict[str, Any]
        record_path = triage_dir / "triage.json"

        try:
            collect_info = self._collect(deadline, tracker, triage_dir)
            collected = collect_info["node_ids"]
            if not collected:
                deadline_exhausted = collect_info.get("timed_out", False)
                summary = (
                    "样例用例收集失败或超时，未启动任何试跑。"
                    if not deadline_exhausted
                    else "总时限在收集阶段用尽，未启动任何试跑。"
                )
                return self._finalize(
                    triage_id=triage_id,
                    started_at=started_at,
                    started=started,
                    target=target_node_id,
                    candidates=candidate_node_ids,
                    timeout_seconds=timeout_seconds,
                    verdict=verdict,
                    summary=summary,
                    runs=runs,
                    pairs=pair_records,
                    reproduction=None,
                    excluded=[],
                    insufficient=list(candidate_node_ids),
                    not_attempted=list(candidate_node_ids),
                    deadline_exhausted=deadline_exhausted,
                    collect=collect_info,
                    tracker=tracker,
                    triage_dir=triage_dir,
                    record_path=record_path,
                    stopped_early=False,
                )

            unknown = [
                nid
                for nid in [target_node_id, *candidate_node_ids]
                if nid not in collected
            ]
            if unknown:
                raise OrderTriageInputError(
                    "以下 node id 不在样例套件中：" + ", ".join(unknown)
                )

            # ---- 第一步：单跑目标，必须通过才继续配对 ----
            baseline = self._run_trial(
                run_id="01-baseline",
                kind="single",
                requested_order=[target_node_id],
                prerequisite=None,
                process_seq=1,
                deadline=deadline,
                tracker=tracker,
                triage_dir=triage_dir,
            )
            runs.append(baseline)
            baseline_status = baseline["status"]
            if baseline_status != STATUS_TARGET_PASSED:
                if baseline_status in (STATUS_TIMED_OUT, STATUS_ABNORMAL_EXIT):
                    exceeded_total = baseline["timeout_reason"] == "deadline"
                    if exceeded_total:
                        deadline_exhausted = True
                    else:
                        partial_trial = True
                    summary = (
                        "目标单跑超时，已终止并回收子进程；无法确认目标单独通过，证据不足。"
                        if exceeded_total
                        else "目标单跑进程异常结束，无法确认其单独通过，证据不足。"
                    )
                    verdict = "insufficient_evidence"
                elif baseline_status == STATUS_TARGET_NOT_PASSED:
                    verdict = "target_did_not_pass_alone"
                    summary = (
                        "目标单独运行未通过，配对复现的前提不成立；"
                        "未尝试任何前置用例。"
                    )
                else:
                    verdict = "insufficient_evidence"
                    summary = (
                        f"目标单跑未正常结束（{baseline_status}），"
                        "无法确认其单独通过；未尝试配对，证据不足。"
                    )
                return self._finalize(
                    triage_id=triage_id,
                    started_at=started_at,
                    started=started,
                    target=target_node_id,
                    candidates=candidate_node_ids,
                    timeout_seconds=timeout_seconds,
                    verdict=verdict,
                    summary=summary,
                    runs=runs,
                    pairs=pair_records,
                    reproduction=None,
                    excluded=[],
                    insufficient=list(candidate_node_ids),
                    not_attempted=list(candidate_node_ids),
                    deadline_exhausted=deadline_exhausted,
                    collect=collect_info,
                    tracker=tracker,
                    triage_dir=triage_dir,
                    record_path=record_path,
                    stopped_early=False,
                    partial_trial=partial_trial,
                )

            # ---- 第二步：逐个候选前置配对（顺序试跑，首个复现即停）----
            excluded: list[str] = []
            insufficient: list[str] = []
            not_attempted: list[str] = []
            process_seq = 1
            for index, prereq in enumerate(candidate_node_ids, start=1):
                if time.monotonic() >= deadline:
                    deadline_exhausted = True
                    not_attempted.extend(candidate_node_ids[index - 1 :])
                    break
                process_seq += 1
                pair = self._run_trial(
                    run_id=f"{index + 1:02d}-pair-{index}",
                    kind="pair",
                    requested_order=[prereq, target_node_id],
                    prerequisite=prereq,
                    process_seq=process_seq,
                    deadline=deadline,
                    tracker=tracker,
                    triage_dir=triage_dir,
                )
                runs.append(pair)
                pair_entry = {
                    "prerequisite_node_id": prereq,
                    "target_node_id": target_node_id,
                    "run_id": pair["run_id"],
                    "status": pair["status"],
                    "normal_exit": pair["normal_exit"],
                    "actual_execution_order": pair["actual_execution_order"],
                    "results": pair["results"],
                }
                pair_records.append(pair_entry)

                if pair["status"] == STATUS_REPRODUCED:
                    reproduction = {
                        "prerequisite_node_id": prereq,
                        "target_node_id": target_node_id,
                        "run_id": pair["run_id"],
                        "process_seq": pair["process_seq"],
                        "prerequisite_result": next(
                            (
                                item
                                for item in pair["results"]
                                if item.get("node_id") == prereq
                            ),
                            None,
                        ),
                        "target_result": next(
                            (
                                item
                                for item in pair["results"]
                                if item.get("node_id") == target_node_id
                            ),
                            None,
                        ),
                    }
                    verdict = "reproduced"
                    summary = (
                        f"复现成功：前置 {prereq} 通过后，目标 {target_node_id} "
                        "在 teardown 之后被判为本体失败（failure_phase=call）。"
                    )
                    disposed = True
                    break

                if pair["status"] == STATUS_EXCLUDED:
                    excluded.append(prereq)
                elif pair["timed_out"] or pair["status"] == STATUS_ABNORMAL_EXIT:
                    if pair["timeout_reason"] == "deadline":
                        deadline_exhausted = True
                    else:
                        partial_trial = True
                    insufficient.append(prereq)
                    not_attempted.extend(candidate_node_ids[index:])
                    break
                else:
                    insufficient.append(prereq)
                # 其他异常状态：继续尝试下一个候选（若还有时限）

            if not disposed:
                if not deadline_exhausted and not insufficient and not not_attempted:
                    verdict = "excluded"
                    summary = (
                        f"未复现：{len(candidate_node_ids)} 个候选前置均与目标按序"
                        "跑完、进程正常结束且两条用例通过，可排除这些前置用例。"
                    )
                else:
                    verdict = "insufficient_evidence"
                    parts = []
                    if excluded:
                        parts.append(f"已排除：{', '.join(excluded)}")
                    if insufficient:
                        parts.append(f"证据不足：{', '.join(insufficient)}")
                    if not_attempted:
                        parts.append(f"未试跑（时限/提前结束）：{', '.join(not_attempted)}")
                    if deadline_exhausted:
                        parts.append("总时限已用尽，已回收全部子进程")
                    summary = (
                        "未复现，但并非所有候选配对都满足排除条件，"
                        "证据不足。"
                        + ("；".join(parts) if parts else "")
                    )

            return self._finalize(
                triage_id=triage_id,
                started_at=started_at,
                started=started,
                target=target_node_id,
                candidates=candidate_node_ids,
                timeout_seconds=timeout_seconds,
                verdict=verdict,
                summary=summary,
                runs=runs,
                pairs=pair_records,
                reproduction=reproduction,
                excluded=excluded,
                insufficient=insufficient,
                not_attempted=not_attempted,
                deadline_exhausted=deadline_exhausted,
                collect=collect_info,
                tracker=tracker,
                triage_dir=triage_dir,
                record_path=record_path,
                stopped_early=disposed,
                partial_trial=partial_trial,
            )
        finally:
            # 无论是找到复现提前结束、时限用尽还是异常退出，都回收本次子进程
            tracker.reap_all()

    def _finalize(
        self,
        *,
        triage_id: str,
        started_at: str,
        started: float,
        target: str,
        candidates: list[str],
        timeout_seconds: float,
        verdict: str,
        summary: str,
        runs: list[dict[str, Any]],
        pairs: list[dict[str, Any]],
        reproduction: dict[str, Any] | None,
        excluded: list[str],
        insufficient: list[str],
        not_attempted: list[str],
        deadline_exhausted: bool,
        collect: dict[str, Any],
        tracker: _ChildTracker,
        triage_dir: Path,
        record_path: Path,
        stopped_early: bool,
        partial_trial: bool = False,
    ) -> dict[str, Any]:
        # 记录前先兜底回收：保证响应里的 live_children_at_end 反映真实状态，
        # 且不会把仍在运行的子进程留给调用方
        tracker.reap_all()
        child_records = tracker.public_records()
        result = {
            "triage_id": triage_id,
            "target_node_id": target,
            "candidate_node_ids": candidates,
            "timeout_seconds": timeout_seconds,
            "started_at": started_at,
            "finished_at": _now_iso(),
            "elapsed_seconds": round(time.monotonic() - started, 4),
            "verdict": verdict,
            "summary": summary,
            "reproduced": verdict == "reproduced",
            "reproduction": reproduction,
            "excluded_candidate_node_ids": sorted(excluded),
            "insufficient_evidence_candidate_node_ids": sorted(insufficient),
            "not_attempted_candidate_node_ids": sorted(not_attempted),
            "stopped_early": stopped_early,
            "deadline_exhausted": deadline_exhausted,
            "partial_trial": partial_trial,
            "collect": collect,
            "baseline_run": next(
                (run for run in runs if run["kind"] == "single"), None
            ),
            "pair_runs": [run for run in runs if run["kind"] == "pair"],
            "pairs": pairs,
            "runs": runs,
            "processes_started": len(child_records),
            "trial_processes_started": sum(
                1 for c in child_records if c["purpose"] == "trial"
            ),
            "collect_only_processes_started": sum(
                1 for c in child_records if c["purpose"] == "collect"
            ),
            "killed_processes": sum(1 for c in child_records if c["killed"]),
            "reaped_processes": sum(1 for c in child_records if c["reaped"]),
            "live_children_at_end": tracker.live_pids(),
            "children": child_records,
            "triage_dir": str(triage_dir),
            "record_file": str(record_path),
        }
        atomic_write_json(record_path, result)
        return result


def collect_sample_node_ids(timeout_seconds: float = 30.0) -> dict[str, Any]:
    """供 GET 接口列出样例 node id；同样带超时与整组回收。"""
    triage = OrderTriage()
    deadline = time.monotonic() + float(timeout_seconds)
    triage_dir = triage.output_root / (
        "collect-"
        + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")[:-3]
        + "-"
        + uuid.uuid4().hex[:8]
    )
    triage_dir.mkdir(parents=True, exist_ok=True)
    tracker = _ChildTracker()
    try:
        info = triage._collect(deadline, tracker, triage_dir)
        return {
            "samples_dir": str(triage.samples_dir),
            "node_ids": info["node_ids"],
            "timed_out": info["timed_out"],
            "exit_code": info["exit_code"],
            "error": info["error"],
            "live_children_at_end": tracker.live_pids(),
        }
    finally:
        tracker.reap_all()
