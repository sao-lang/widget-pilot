# Change: 1c42587a / 2026-12-01 / confirmed

## Why
`validate_chain` 21 个参数中 `embedder`/`classifier`/`gateway`/`on_fallback` 在 ADR-020 D2 删除 step11 后成为零引用残骸，调用方仍逐层透传；`child_task`（18e0e96 加入）只有形参和透传，函数体无读取点，扇出子任务的规划切片描述被生成级充分性门禁误拒（S03 根因）。用户要求先落 ADR 再改码，并补齐本机真跑证据。

## Delta
- 删除：`validate_chain.embedder`、`validate_chain.classifier`、`validate_chain.gateway`、`validate_chain.on_fallback` 四个形参；`build_validator.embedder`、`build_validator.classifier`、`build_validator.gateway` 三个入参；worker.py / tests/realmodel/assembly.py 对应注入与仅服务于这些注入的局部构造；guardrail_adapter.py 的 `on_fallback` lambda 透传。
- 新增：`validate_semantic(..., skip_sufficiency: bool = False)` 显式开关，仅控制 step2 描述充分性；`validate_chain` 把 `child_task` 映射为 `skip_sufficiency=child_task`。
- 保留：`services/guardrails/ports.py` 端口定义、`services/guardrails/intent_cascade.py::classify_intent` 与其独立单测（ADR-020 D2）；`clarification_reply` → `grid_confirmed` 映射不变。

## Invariants
- `child_task=True` 只跳过 step2 描述充分性；step0 越界、step7 注入/PII、附件 role 明确性、step3 规格缺失/冲突与 grid 解析全部照常拦截。
- 不得用 `grid_confirmed`/`clarification_reply` 顶替 `child_task`；两个开关独立，澄清态语义不被污染。
- 不改公共契约/schema/enums，`pnpm contracts:check` drift 为空；不改 ReasonCode 集合。
- 测试替身只放 `tests/support`，生产源码不留 fake/内存桩；缺配置 fail-fast 不变。
- 既有未提交改动（docs 三份、`services/orchestrator/adapters.py`、`guardrail_adapter.py`、`events.py` 与 `.conductor/probes/*`）语义与文件状态不被本次覆盖。

## Affected
- `services/orchestrator/validate_chain.py`（签名 + 语义层调用 + docstring/注释）
- `services/guardrails/semantic.py`（新参数 + step2 条件 + docstring）
- `services/orchestrator/guardrail_adapter.py`（build_validator 签名/导入/透传/模块 docstring）
- `services/orchestrator/worker.py`、`tests/realmodel/assembly.py`（装配清理）
- `tests/unit/test_m06_acceptance.py`（embedder/classifier 实参清理）、新增 `tests/unit/test_validate_child_task_sufficiency.py`
- 文档：`docs/设计/设计决策总集.md` ADR-006 v2；`docs/代码精读/03-M08出护栏三道门禁链路.md` 行号/参数表同步

## Acceptance
- FR-1 / AC-1：`validate_chain` 参数 21→17，AST 实测零引用删除项在全仓无残留调用点。
- FR-2 / AC-2：`child_task=True` 短规划片段过充分性；`False` 仍 `INPUT_INVALID`；`True` 时注入/PII/role 歧义仍拦截。
- FR-3 / AC-3：`tests/unit/test_m06_*`、`test_scenario_fixes_20261127.py`、`test_v3_child_clarification_state.py` 与新测试本机真跑通过。
- FR-4 / AC-4：`.venv/Scripts/ruff.exe check .` rc=0；`pnpm contracts:check` rc=0 drift=[]。
- FR-5 / AC-5：pyright 不新增错误（仓库历史基线）。
- FR-6 / AC-6：source_purity --strict 对改动文件 rc=0；review Blocker=0。

## Open
- pyright 历史基线错误不在本次清理范围（用户明确「不新增即可」）。
- 未要求 git 提交，本次改动留工作区。
