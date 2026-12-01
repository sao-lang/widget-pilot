# Change: 1c42587a / 2026-12-01 / confirmed

## Why
用户发现多文件 pylance 报错并要求全量审查。本机 pyright 实测 566 errors / 53 文件，绝大多数是 `JsonValue` 递归联合在访问点未窄化导致的重复报错；错误噪声掩盖真实问题，且影响编辑器体验。用户已拍板全量清零并补齐注释。

## Delta
- 新增：对 53 个报错文件按根因批量收口类型（生产代码用 `isinstance`/`cast` 在已确知形态处窄化；测试代码在 helper 返回处收口静态类型）。
- 新增：修复处补 why 注释，dispatcher/brief_store/provider 等报错集中模块补模块级 docstring。
- 无遗留（核对依据：本次仅改类型注解与注释，无新增/废弃语义、无接口或 schema 变更；无需删除符号）。

## Invariants
- 不改任何函数/类的运行期行为、返回值、错误语义（不把异常变成静默跳过）。
- 不降低 pyright 规则级别、不改断言造假绿、不新增 fake/桩代码。
- 不改公共契约、schema、接口签名；`pnpm contracts:check` drift 保持为空。
- 用户既存未提交的 ADR-030 相关改动（10 改 1 新增）语义与暂存状态不变。

## Affected
- 报错文件 53 个（Top: tests/unit/test_t6_attachment_clarify.py、tests/integration/test_m11_metrics_trends_pg.py、tests/unit/test_t3_continue_routing.py、tests/unit/test_t4_brief_merge.py；生产代码 services/orchestrator/dispatcher.py、services/orchestrator/tasks/brief_store.py、packages/agent_core/model/provider.py）。
- 类型源：`packages/agent_core/types.py`（`JsonValue`/`JsonObject` 定义，需核对其窄化辅助形态）。
- 设计文档：无接口/架构/schema 变更 → 无文档同步项（S5 显式核对，声明无影响）。

## Acceptance
- FR-1 / AC-1：`npx pyright --pythonpath .venv/Scripts/python.exe` rc=0 且 0 errors（基线 566 全清）。
- FR-2 / AC-2：`.venv/Scripts/python.exe -m pytest -q` 全绿，无新增 skip。
- FR-3 / AC-3：`.venv/Scripts/python.exe -m ruff check .` rc=0。
- FR-4 / AC-4：`pnpm contracts:check` rc=0 且 drift=[]。
- FR-5 / AC-5：source_purity --strict rc=0（新增代码无 fake/stub/无注释占位）。
- FR-6 / AC-6：修复处 why 注释与关键模块 docstring 落文件，diff 可核对。
- FR-7 / AC-7：提交前 `git status --short` 与 `git diff --cached --stat` 核对，用户既存 10 改 1 新增未入暂存区。

## Open
- 已否决：降低 pyright 规则级别求绿（用户规格 R12，属掩盖非修复）。
- 范围外：前端 tsc/eslint（用户原话为 pylance，Python 类型检查器）。
