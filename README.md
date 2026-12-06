# pytest 续跑 API（FastAPI）

CI 测试进程中途退出后，发布人员在 **Swagger UI（`/docs`）** 上启动 / 中止
pytest 子进程，并按**原轮次**续跑同一轮回归。用例只在**清理（teardown）
结束后**才写最终结果；续跑只补跑尚无最终结果的用例；报告保留全部历史
通过 / 失败结果，并列出补跑项与累计启动的测试进程数。

## 目录结构

```
app/                        # FastAPI 服务
├── config.py               # 环境变量配置（数据目录、回归目录、超时等）
├── store.py                # 轮次持久化：round.json / 结果分片 / 事件 / 标记
├── runner.py               # 子进程启动、监控(watchdog)、中止(SIGTERM→SIGKILL)、续跑
├── triage.py               # 顺序依赖排查：单跑目标 + 逐个配对、总时限、子进程回收
├── schemas.py              # 排查接口的请求/响应模型（/docs 可见）
└── main.py                 # HTTP API + Swagger 文档
regression/                 # 内置回归套件（在 pytest 子进程中实跑）
├── pytest_rerun_plugin.py  # 子进程侧插件：白名单过滤、teardown 后定稿、清理失败记失败
├── conftest.py             # 带耗时的会话级 fixture + 清理等待/清理失败 fixture
├── pytest.ini              # norecursedirs=order_samples，样例不参与默认回归
├── tests/                  # 8 个内置用例（通过/失败/跳过/清理等待/清理失败）
└── order_samples/          # 随仓库附带的顺序依赖样例套件（独立 pytest.ini）
    └── tests/              # 目标 + 泄漏状态/无副作用/清理报错/变慢 四类前置
tests/                      # 服务端到端自测（真实起 pytest 子进程）
scripts/run_local.sh        # 本地起服务
scripts/run_e2e.sh          # 跑端到端自测
Dockerfile
docker-compose.yml
requirements.txt
```

## 快速开始（Docker Compose）

```bash
docker compose up --build -d
# 打开 http://localhost:8000/docs 即可操作
curl http://localhost:8000/health
```

数据保存在命名卷 `rerun-data` 中；容器 / 服务重启后轮次结果不丢，
启动时会把失去进程的 `running` 轮次自动标记为 `aborted` 等待续跑。

本地无 Docker 时：`scripts/run_local.sh`（需要 Python 3.11+）。

## 操作流程（均可在 /docs 点击）

| 步骤 | 接口 | 说明 |
| --- | --- | --- |
| 1 | `POST /api/rounds/start` | collect-only 收集全部 node id 后启动第 1 个 pytest 子进程 |
| 2 | `GET /api/rounds/{id}/status` | 查状态、已通过/失败数、pending、`teardown_waiting`、进程信息 |
| 3 | `POST /api/rounds/{id}/abort` | 放行清理等待 + 整进程组 SIGTERM，超时升级 SIGKILL |
| 4 | `POST /api/rounds/{id}/resume` | **旧进程退出后**才允许；只跑无最终结果的用例，进程序号 +1 |
| 5 | `POST /api/rounds/{id}/release-wait` | 放行停在清理阶段的用例 |
| 6 | `GET /api/rounds/{id}/report` | 历史结果、补跑清单、累计进程数 |

另有 `GET /api/rounds`（轮次列表）、`GET /api/rounds/latest/status`、
`GET /health`。所有冲突操作（运行中续跑、无进程时中止等）返回 `409`。

## 顺序依赖排查（`/docs` 上的独立入口）

CI 里“单跑能过、跟在别的用例后面却失败”时，用
`POST /api/triage/order` 定位可疑前置用例。请求体：

| 字段 | 说明 |
| --- | --- |
| `target_node_id` | 目标用例 node id |
| `candidate_node_ids` | 1～6 个可疑前置用例 node id，按给定顺序逐个配对 |
| `timeout_seconds` | 整次排查总时限（收集 + 单跑 + 全部配对） |

固定使用随仓库附带的样例套件 `regression/order_samples`
（`GET /api/triage/samples` 可列出 node id）。排查规则：

1. 先用**全新 pytest 进程单跑目标**；目标未通过就不再配对（`target_did_not_pass_alone`）。
2. 再按顺序逐个配对：**同一新进程**里先跑前置、再跑目标；每次都启用新进程，
   不复用上一试跑的进程。
3. 从插件事件核对**实跑顺序**；配对必须按序跑完、进程正常结束（exit 0/1），
   前置 passed，目标在清理（teardown）后判为**本体失败**（`failure_phase=call`），
   才把这对用例作为复现步骤。找到一对即结束（`stopped_early=true`）。
4. 时限用尽或提前结束，都会回收本次启动的全部子进程（独立进程组，
   SIGTERM→`RERUN_KILL_GRACE` 后 SIGKILL）；响应里回报
   `processes_started`（含 1 个收集进程）、`trial_processes_started`、
   `killed_processes`、`reaped_processes`、`live_children_at_end`。
5. 未复现时，只有**每对都正常结束且两条用例按序通过**才返回
   `excluded`（可排除这些前置）；否则 `insufficient_evidence`，
   并分别列出已排除 / 证据不足 / 未试跑的候选。

返回体包含 `verdict`、`summary`、`baseline_run`、`pair_runs`（每项的
实跑顺序、各用例最终结果、exit code、是否被 kill）、`reproduction`
（复现步骤）、以及全部子进程记录。排查记录写到独立的
`DATA_DIR/triage/<triage_id>/triage.json`，**不创建测试轮次**，因此
排查结果不会写入任何原轮次报告（可与正常轮次并发运行）。

样例套件（`regression/order_samples`，被 `regression/pytest.ini` 的
`norecursedirs` 排除在默认回归之外）：

| 样例用例 | 行为 |
| --- | --- |
| `test_zzz_target.py::test_target_requires_clean_state` | 目标：单跑通过；前面有状态泄漏则本体失败 |
| `test_aaa_polluter.py::test_leaks_process_state` | 前置：通过，但泄漏进程内状态 → 复现 |
| `test_bbb_harmless.py::test_uses_state_but_cleans_up` | 前置：通过且清理回滚 → 可排除 |
| `test_ccc_teardown_error.py::test_body_passes_teardown_fails` | 前置本体通过、清理报错 → 证据不足 |
| `test_ddd_slow.py::test_slow_prerequisite` | 故意变慢，用于验证总时限与子进程回收 |


## 关键设计

### 1. 单项清理结束才定结果；清理报错算该项失败

插件 `pytest_rerun_plugin.py` 缓存每条用例的 setup/call/teardown 三段
`TestReport`，**只在 teardown 报告产生时**才向 `results-<seq>.jsonl`
写一条最终结果：

- teardown 失败（含 fixture finalizer 抛错）→ `outcome=failed,
  failure_phase=teardown`，即使本体断言通过；
- 本体断言失败 → `failure_phase=call`；setup 失败 → `failure_phase=setup`；
- 跳过 → `skipped`；否则 `passed`。每条结果带三阶段累计耗时与进程序号。

### 2. 清理阶段等候与查询

`waits_in_teardown` fixture 在用例 teardown 时写 `teardown_wait.flag`
（内容为 node id）并轮询 `teardown_release.flag`。status 接口的
`teardown_waiting` 字段可查“是否已到该阶段 / 是哪条用例”；
`release-wait` 接口创建放行标记。等待超时（默认 300s，
`RERUN_TEARDOWN_WAIT_TIMEOUT` 可调）按该用例失败处理。

### 3. 中断续跑只补跑无结果项

子进程被中止时，正在执行 / 清理未完成的用例**没有结果分片记录**。
续跑时用首轮 collect-only 保存的 `all_node_ids.json` 减去
`merged_results()` 的 key，得到 pending 清单，通过 `--only` 白名单
让 pytest 只执行这些用例。已通过 / 已失败的结果原样保留
（`process_seq` 标明来自哪个子进程）。

### 4. 进程模型与守护

- 每次 start/resume 起一个独立 pytest 子进程（独立进程组），
  `process_count` 单调累计；watchdog 线程 `wait()` 回收并落终态。
- abort：先 touch 放行标记（避免卡在清理等待），再 SIGTERM 整组，
  `RERUN_KILL_GRACE` 秒后 SIGKILL。
- 服务重启：`lifespan` 中 `recover_on_startup()` 把无句柄的 running
  轮次标记为 aborted。
- 轮次数据全部原子落盘（临时文件 + `os.replace`），结果按进程分文件
  追加，跨进程无写冲突。

## 内置用例（8 条，总耗时约 5s/进程）

| 用例 | 预期 |
| --- | --- |
| `test_ok_one/test_ok_two/test_ok_three/test_ok_four` | passed（驱动会话级 fixture） |
| `test_assertion_failure` | failed（call 阶段） |
| `test_waits_during_teardown` | teardown 阻塞至放行，放行后 passed |
| `test_body_passes_but_teardown_fails` | **failed（teardown 阶段）**，本体通过 |
| `test_skipped_case` | skipped |

## 自测

```bash
scripts/run_e2e.sh
```

包含 4 个真实子进程场景：完整轮次（清理等待/放行/清理失败定稿）、
abort 后续跑（只补 pending、历史结果保留、累计进程数=2）、
运行中续跑 409、服务重启孤儿轮次恢复后续跑；外加 `tests/test_4_order_triage.py`
的顺序排查场景（复现即停、排除、目标未单跑通过、总时限回收子进程、
参数校验、排查不写入原轮次）。

## 待补项 / 已知边界

- 单 uvicorn worker 设计：进程句柄保存在内存，多 worker 需外接任务队列。
- 暂无鉴权 / 多用户并发控制；同一轮次的写操作由进程内锁串行化。
- 报告目前为 JSON；如需 JUnit XML / HTML 可在插件侧追加 reporter。
- 内置用例的耗时为 `sleep` 模拟；接真实项目时替换 `regression/` 即可，
  插件协议（`--round-dir/--process-seq/--only`）不变。
- 排查接口固定使用内置样例套件，尚不支持指向任意项目目录（需扩展
  `RERUN_ORDER_SAMPLES_DIR` 与收集校验）；排查为同步长请求，随用例耗时
  可能阻塞单个 worker，生产化建议改为后台任务 + 轮询。
- 单次试跑另有 `RERUN_ORDER_TRIAL_MAX`（默认 120s）硬上限，与总时限取小；
  触发时 `partial_trial=true`，与“总时限用尽”区分。
- pytest 退出码 0（全过）与 1（有失败）都视为正常结束；2/3/4/5 视为异常
  （中断/内部错误/用法错误），该次试跑不作为排除依据。
