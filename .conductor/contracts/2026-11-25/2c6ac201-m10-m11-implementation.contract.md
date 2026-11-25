# Change: 2c6ac201 / 2026-11-25 / confirmed

## Why
M10（知识检索与评测域）与 M11（治理观测与成本域）设计已定稿但代码只有空壳（retriever/eval_runner 健康进程、无治理目录），且 8 处设计与已落地模块/契约冲突。用户要求：先拷问设计消解矛盾，再在真实容器环境 TDD 实现，接通已完成模块（M04/M05/M06/M07/M08/M09），后续模块缺口标注、模型留真实接线+mock 测试、源码零测试桩、设计代码双向同步。

## Delta
- 新增 `services/retriever/`：四层语料、D-1 六门入库、硬过滤→RRF→rerank→预算裁剪、版本快照、负例回流。
- 新增 `services/eval_runner/`：复用内核评测库，服务化离线回放+rubric7类+回归门禁+分布/置信区间。
- 新增 `services/control_plane/observability/`、`services/control_plane/governance/`、`services/control_plane/cost/`：trace/审计镜像、纯代码治理策略、成本分账聚合、告警。
- 新增迁移 `0020_m10_m11`：语料/评测/trace/治理共 11 张表（复用 M04/M06/M07 三张已落表，不另建重复表）。
- 新增 `PgRetrievalPort` 并注入 worker 装配；M09 删除事件接 M10 撤回；检索快照回灌复现指纹。
- 设计约束：M10/M11 只提供数据源函数，不注册指标路由（主责归 M11）；文档事件枚举以契约 18 种为准。
- 删除 `AttachmentInsight.confidence`（M05 定稿字段替代，见 C1）。

## Invariants
- `packages/contracts` 单一事实来源：不改 `AgentEventKind`/`ReasonCode` 值域；契约门禁 `drift=[]`。
- M04 `PgAuditLedger` hash 链、M06 `PgGuardHitStore` 链、M07 `PgCostLedger` 幂等键语义不变。
- 私有数据不共享（D-1）：附件原文/账号/PII 永不入库；入库含 `/original` 引用即拒。
- 降级不降安全、业务失败不 retry、门禁不可在线关闭（M11 硬约束）。
- 源码零 fake/stub；测试桩仅在 `tests/support/`。
- 不触碰主 worktree 在做的 V3 改动与共享库（0021_turn_branch）；本 worktree head 0019 + 新迁移。

## Affected
- 模块：M04/M05/M06/M07/M08/M09（接线点）、M02（契约）、M12/M15/M18/M19/M20（缺口标注）。
- 设计文档：`docs/modules/M10-知识检索与评测域.md`、`docs/modules/M11-治理观测与成本域.md`、`docs/modules/00-总览与模块地图.md`（状态行）、`docs/modules/M10-模型依赖与测试缺口标注.md`（新增）、`docs/modules/M11-模型依赖与测试缺口标注.md`（新增）。

## Acceptance
- AC-1 `git worktree list` 含 feature/m10-m11；独立库 `widgetpilot_m10m11` 可连。
- AC-2 `.venv/Scripts/python.exe -m pytest -q` 全绿（真 PG/Redis，exit 0）；M10/M11 新增用例非 skip。
- AC-3 `pnpm contracts:check` drift=[]；`pnpm gen:python`/`gen:zod`/`gen:openapi`/`gen:enums` 后无 diff。
- AC-4 `npx pyright --pythonpath .venv/Scripts/python.exe` 0 errors；`.venv/Scripts/python.exe -m ruff check .` 全绿。
- AC-5 `source_purity.py check --strict` 新增目录 rc=0。
- AC-6 `coverage_check.py` rc=0（20 行）；`contract_check.py` rc=0。
- AC-7 `removal_check.py` 无残留（`confidence`/`skill` 事件/自建三表计划）。
- AC-8 迁移 `alembic upgrade head` 在独立库到 `0020_m10_m11_*` 成功。
- AC-9 review_gate Blocker=0（独立子代理）；`commitment_ledger check --strict` rc=0。

## Open
- 真实 embedding/rerank/向量库端点（M20 未落地）：本轮留 `EmbeddingPort`/`RerankPort` 真实接线 + fail-fast/degraded，测试 mock；缺口写入 `M10-模型依赖与测试缺口标注.md`。责任人 M20。
- M08 V3 门禁未串 `run()`、sandbox_minutes 恒 0：真依赖上游模型回路，本轮不改 M08 结论，代码占位注释 + M10/M11 缺口文档标注。责任人 M08+M07。
- M18 trace 可视化、M19 评测体系 UI、M20 Provider 切换：后续模块，本轮只产出数据面与接口，不实现 UI/切换。
- SSE reasoning tail（ADR-008）：用户已拍板不做，保持接线不动。
- 告警/评分/检索阈值影子期校准：版本化常量 + 影子校准中标记，不伪装原文结论。责任人 M10+M11。
- 兼容层：无（本轮为新增模块，不建新旧双轨）。
