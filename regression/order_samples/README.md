"""顺序依赖样例套件：演示“单跑通过、跟在某前置后面失败”。

建议排查目标：``tests/test_zzz_target.py::test_target_requires_clean_state``

- 前置 1：``tests/test_aaa_polluter.py::test_leaks_process_state``
  —— 正常通过，但会污染进程内共享状态；在它后面跑目标会复现本体失败。
- 前置 2：``tests/test_bbb_harmless.py::test_uses_state_but_cleans_up``
  —— 正常通过且不留下副作用；与目标配对不会复现。
- 前置 3：``tests/test_ccc_teardown_error.py::test_body_passes_teardown_fails``
  —— 本体通过但清理阶段报错；配对结果无法作为排除依据（证据不足）。
- 前置 4：``tests/test_ddd_slow.py::test_slow_prerequisite``
  —— 故意变慢，用于验证排查总时限到点时的子进程回收。

在 ``/docs`` 的 ``POST /api/triage/order`` 中：
目标填 ``tests/test_zzz_target.py::test_target_requires_clean_state``，
可疑前置填上面 1～4 个 node id，先只填前置 1 即可看到复现。
"""
