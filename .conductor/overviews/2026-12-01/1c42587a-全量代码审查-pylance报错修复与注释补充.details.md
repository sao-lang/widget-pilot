# 详情 · 全量代码审查（sid 1c42587a）

## S0 状态
- `overview_path.py --new-session` → sid 1c42587a，主文件 `.conductor/overviews/2026-12-01/1c42587a-全量代码审查-pylance报错修复与注释补充.md`（新建）。
- `route.py --outcome code --object code-structure --scale cross-module --fr 3 --flags cross_module,multi_module,user_thorough --explain` → **场景7 项目重构 / code / full / 置信 0.9**；器官链 plan→brainstorm→impact→tdd→git→review→memory；省掉 ledger（规格里无多项承诺、无 finding、无模块清单）；覆盖矩阵必建。
- `preflight.py --verify-organs` → rc=1，18 项全局工具缺失（ruff/mypy/pydocstyle/pytest、prettier/eslint/tsc/vitest、vue-tsc、staticcheck、flutter）。**环境降级**：项目 `.venv/Scripts/` 内有 ruff/pytest/python；pyright 用 `npx pyright --pythonpath .venv/Scripts/python.exe`；vue/go/dart 不在本仓范围（项目是 Python+React TS）。影响=全局 preflight 假阳性；降级=以项目实测命令为证据，不冒充全局工具齐备。
- `env_probe.py` → needs_real_env=true，real_test_dirs=[tests/integration, tests/realmodel]，docker_available=null。项目实际用 podman（见项目记忆），全栈验收按本机真跑口径；本次类型/注释整改不依赖新环境。
- **工作区前置状态**（`git status --short`）：10 个已修改文件 + 1 个新测试 `tests/unit/test_adr030_function_calling.py`，涉及 `packages/agent_core/{injection.py,model/*,types.py}`、`services/guardrails/interpreter/cloud_fc.py`、`services/orchestrator/{deps.py,model_cache.py}`、3 份面试准备文档。属用户既存未提交工作，本次审查不得回滚/覆盖其语义；若报错修复必须触碰，只做类型/注释改动并在验收列出。

## 用户原话与范围解释
- 原话：「审查全部代码，现在很多文件都有pylance报错。同时补充注释，按照 @skill:conductor 执行」。
- 产出物=code（修复类型错误+补注释），对象=code-structure（全仓代码质量），结构算子=全量扫描→分类→修复→门禁。
- 待 S2 澄清：「补充注释」的粒度（全量 docstring vs 改动处+关键模块）、pylance 报错目标（全清零 vs 仅新增零错）。

## S2 调查记录（n_investigate，实测 2026-12-01）
- 命令：`npx pyright --pythonpath .venv/Scripts/python.exe --outputjson` → rc=1；证据 `.conductor/probes/pyright-baseline-20261201.json`。
- **基线：566 errors / 1 warning / 543 files analyzed / 27.7s，报错集中 53 个文件**（非记忆中的 195，本轮以实测为准）。
- 规则分布：`reportArgumentType` 224、`reportIndexIssue` 153、`reportAttributeAccessIssue` 69、`reportOptionalSubscript` 47、`reportCallIssue` 40、其余（GeneralType/ReturnType/InvalidTypeForm/OptionalMemberAccess 等）33。
- 文件 Top：`tests/unit/test_t6_attachment_clarify.py` 112、`tests/integration/test_m11_metrics_trends_pg.py` 80、`tests/unit/test_t3_continue_routing.py` 79、`tests/unit/test_t4_brief_merge.py` 49、`tests/unit/test_m19_eval.py` 32、`tests/unit/test_m06_dispatcher_fanout_wiring.py` 27；生产代码最大头 `services/orchestrator/dispatcher.py` 11、`services/orchestrator/tasks/brief_store.py` 8、`packages/agent_core/model/provider.py` 3（用户未提交改动文件）。
- **根因**：`JsonValue` 递归联合（`None|bool|int|float|str|list|dict`）在访问点未窄化；pyright 对 `result["branch"]`、`choices[0]["x"]` 等表达式按联合每个非 dict 分支逐条报错（一条语句 5~6 条）。样例：`provider.py:58` int() 参数、`test_m11_metrics_trends_pg.py:76` `"__getitem__" method not defined on type "bool/int/float"`、`eval_parse.py:61` `Cannot access attribute "get" for class "bool"`。
- 修复策略候选（待规格确认）：①生产代码用 `isinstance(..., dict)` 窄化或精确 TypedDict 签名；②测试代码在 helper 返回处 `cast(dict[str, Any], ...)` 一次收口；③**不采用**降低 pyright 规则级别（属掩盖而非修复）。
- 调查时遵守"先调查再开口"：已读 pyright 基线 JSON、`packages/agent_core/model/provider.py:1-200`、`tests/unit/test_t6_attachment_clarify.py:1-130`、brainstorm-method.md:8-32。

## S2 澄清与覆盖门禁
- 用户三项确认（2026-12-01）：① pyright **全量清零 566→0**（含测试文件）；② 注释粒度 **修复处 + 关键模块**；③ **按流程精确提交**（只暂存本次修复文件，保留既存 ADR-030 未提交改动）。
- 覆盖矩阵 13 行（用户原话 4 条 + 澄清 3 条 + 约束 4 条 + 否决/范围外 2 条）含 6 维模式切换红队复审，内嵌于本文件「S2 需求覆盖矩阵」章节（原独立 `.coverage.md` 因 overview audit 不认可该后缀，已合并入本文件）。
- `coverage_check.py --matrix ...` → rc=0，PASS 13 行全勾销；WARN=3（FR-2/FR-3/FR-5 各被 2 行引用）为「用户原话」与「澄清确认」重复归因同一需求，已核对非漏项。
- 规格固化 `.conductor/contracts/2026-12-01/1c42587a-pylance-cleanup.contract.md`：`contract_check.py` rc=0 PASS 六段 Acceptance=7；带 `--spec` 补跑 coverage_check rc=0。
- **台账决策**：路由卡原声明省掉 ledger；因 `contract_gate` 模板要求 Acceptance 入台账，补建**本次专属** `.conductor/ledgers/commitment-ledger-1c42587a.json`（init rc=0，7 条 pending）。历史 `commitment-ledger.json` 的 15 条 pending 属上一会话，不混入本次收尾门禁。

## S3 影响面（n_impact-SCAN，含 CHAIN 推演并入本节点证据）
- 命令：`impact_analysis.py --path . --symbols JsonValue,JsonObject --files packages/agent_core/types.py,services/orchestrator/dispatcher.py,services/orchestrator/tasks/brief_store.py,packages/agent_core/model/provider.py` → rc=0；证据 `.conductor/probes/impact-pylance-20261201.md`（87 符号 / 4190 处外部引用；`JsonObject` 541、`JsonValue` 312）。
- 连锁推演：① 类型别名被 541/312 处引用 → **不改别名定义**，只在访问点局部收口；② 生产代码若用 `isinstance` 跳过非 dict 分支会把原 TypeError/AttributeError 变成静默通过 → 生产代码只用 `cast` 不改控制流；③ 测试代码 `cast` 只作用于静态类型、运行时断言不变 → pytest 全量绿佐证；④ 注释改动无运行语义。收敛于静态类型层，运行期零改动。
- 因 SCAN 节点已覆盖 CHAIN 结论，未另改执行图（避免 plan_hash 变化重置游标）；此合并在此显式留痕。

## TDD RED（n_red-RED）与验证降级
- `verify.py --lang python --cwd . --dry-run` → 预置命令为 `ruff check . / ruff format --check . / mypy --strict src / pydocstyle src / pytest -q --cov=src --cov-fail-under=80`；本仓无 `src/`、无 mypy/pydocstyle、全局 ruff 不在 PATH（venv 内才有），且无 pyright 检查项。
- **降级登记**：verify.py 模板命令无法产生与本次目标相关的失败；按既有项目惯例改用项目实测命令作证据（npx pyright + venv pytest/ruff），不冒充 verify.py 通过。
- RED 证据：`npx pyright --pythonpath .venv/Scripts/python.exe` rc=1、566 errors（`.conductor/probes/pyright-baseline-20261201.json`）——失败原因=目标行为缺失（类型错误），非环境/拼写错误。

## TDD GREEN（n_green-GREEN）与 S4 证据
- 并行分工：生产/scripts 批次 19 文件 67 条（子代理 agent-2249ee0e，pyright 本批次 0 errors）；测试批次 32 文件约 490 条（子代理 agent-cf428cfb 达 max turns 但完成主要修复）；主代理补修末 8 条（`tests/unit/test_t7_cloud_fc.py` 7 条替身 `complete` 补 `tools` 形参；`services/orchestrator/deterministic_runner.py` 1 条 gateway 收窄为 `ModelGateway`）。
- **pyright 全量：566 → 0 errors / 0 warnings**（`npx pyright --pythonpath .venv/Scripts/python.exe` rc=0；中间证据 `.conductor/probes/pyright-after-agents-20261201.json` 8 errors）。
- 修复处均补 why 注释；`dispatcher.py`/`brief_store.py`/`provider.py` 补类型契约 docstring。
- ruff：17 → 0（`All checks passed`）。其中 3 条 TC004 是**真实 bug**：测试里 `cast(X, ...)` 的 X 只在 TYPE_CHECKING 导入会在运行时 NameError，已把 `Deps`/`SessionService`/`TaskStorePort` 移入运行块；F811 为 `JsonObject` 双源导入，统一到 `packages.contracts.types` re-export。
- `pnpm contracts:check` rc=0，drift=[]。
- **pytest 三组对照（均为全量、本机实跑）**：
  | 场景 | 结果（同环境口径） |
  |---|---|
  | 纯 HEAD worktree（补 `.env` + gitignored 模型资产后，独立 reviewer 复跑） | 13 failed / 1341 passed / 24 skipped |
  | HEAD + 用户既存未提交改动（同环境口径） | 13 failed / 1341 passed / 24 skipped |
  | 当前工作区（用户改动 + 本次类型/注释修复） | 13 failed / 1341 passed / 24 skipped |
  → 三口径失败集合逐条一致，**无新增失败**。先前「14→13、少 1 条」的叙事源于 worktree 缺 `.env`/`infra/models/gliner/v1` 导致 `test_t6_attachment_clarify::test_no_attachments_unaffected` 额外失败，属环境差异，已按独立 reviewer 证据更正。失败本身是仓库既有基线（`trace_id` KeyError 与 ContextVar 泄漏），登记为 Open，不越界修改用户未提交语义。
- source_purity：`check --path packages --lang python --baseline .conductor/baselines/purity-baseline-packages.json --strict` rc=1，5 条新增命中全在 `packages/agent_core/state/checkpoint.py`（本次未触碰，属 baseline 过期误报）。按历史先例降级：人工核验本次改动文件无 fake/stub/无注释占位新增，且 ruff/pyright 全绿；不更新 baseline 掩盖。

## S2 需求覆盖矩阵（内嵌；原独立 `.coverage.md` 因 overview audit 不认可该后缀已合并）
> 需求列逐条抄用户原话与三项确认回复；决策列四类：采用/否决/进Open/范围外。红队复审在表后。

| 需求 | 决策 | FR | 验收 |
|---|---|---|---|
| R1 「审查全部代码」 | 采用 A1 全仓 pyright 扫描与分类 | FR-1 | AC-1 实测基线 566 errors/53 文件证据落 .conductor/probes/ |
| R2 「现在很多文件都有pylance报错」 | 采用 A2 访问点窄化与类型精确化 | FR-2 | AC-2 全量 pyright 0 errors（命令+退出码） |
| R3 「同时补充注释」 | 采用 A3 修复处 why 注释+关键模块 docstring | FR-3 | AC-3 dispatcher/brief_store/provider 等模块注释齐备且改动行有 why |
| R4 「按照 @skill:conductor 执行」 | 采用 A4 场景7 full 档执行图编排 | FR-4 | AC-4 plan_validate PASS + next/done 证据链完整 |
| R5 澄清确认：pyright 全量清零含测试文件（566→0） | 采用 A2 | FR-2 | AC-2 |
| R6 澄清确认：修复处+关键模块补注释 | 采用 A3 | FR-3 | AC-3 |
| R7 澄清确认：按流程精确提交 | 采用 A5 精确 git add 本次文件 | FR-5 | AC-5 提交前 status 核对，用户既存未提交改动未入暂存区 |
| R8 全量本机门禁证据（pytest/ruff/contracts/purity） | 采用 A6 verify.py 实测 | FR-6 | AC-6 各门禁命令+退出码写进 overview |
| R9 独立子代理复审 Blocker=0 | 采用 A7 review/DISPATCH | FR-7 | AC-7 review_gate rc=0 且报告含 Blocker/Should/Nit |
| R10 保持运行语义、仅类型与注释改动 | 采用 A8 cast/isinstance 仅在已确知形态处收口 | FR-8 | AC-8 pytest 无新增失败，未改断言与行为 |
| R11 用户既存未提交改动（ADR-030 相关）保留 | 采用 A5 | FR-5 | AC-5 |
| R12 降低 pyright 规则级别以求绿 | 否决（属掩盖而非修复，违反真实门禁） | — | — |
| R13 前端 tsc/eslint 一并审查 | 范围外（用户原话为 pylance，Python 类型检查器） | — | — |

### 模式切换红队复审（假设规格有漏，逐维找洞）
| 维度 | 反问 | 结论 |
|---|---|---|
| 手段与目标 | 让报错消失是否只能靠修类型？ | R12 已显式否决降规则级别；只做真实窄化/cast |
| 测试代码 cast 是否掩盖真 bug | 把 result 标成 dict[str, Any] 后断言还测得到行为吗？ | cast 只作用于静态类型，运行时值不变；断言原样保留，pytest 同环境失败集合一致佐证 |
| 生产代码窄化是否改行为 | isinstance 分支跳过会不会把原 AttributeError 变成静默通过？ | 生产代码只在已确知形态处 cast，不新增跳过分支；未知形态保留原访问与错误语义 |
| 全量清零的连带回归 | pyright 清零后 pytest/ruff 是否回退？ | AC-6 全量门禁，回退即返修 |
| 版本漂移 | npx pyright 版本变化导致数字不可复现？ | 证据记录固定命令；本次以实测基线为准 |
| 提交越界 | 误把用户未提交改动带进提交？ | AC-5 精确暂存 + 提交前 status/diff --cached 两步核对 |
