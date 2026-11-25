# M20 Provider 接入层 change-contract（2026-11-26）

## S2 拷问结论（设计 vs 代码事实）

1. **迁移双头（已修）**：master 的 `0020_generation_path` 与 adr008 分支 `0020_agent_event_history`/`0021_turn_branch`、m10-m11 分支 `0020_m10_m11` 撞号 → 线性化为 `0022_generation_path`/`0023_m10_m11`（合并提交内完成）。
2. **agent_event 双轨（本轮收敛）**：M11 `TraceCollector` 自建 `agent_event_mirror`，ADR-008 已有 `agent_event_history`（`RedisEventBus.emit` fail-closed 双写）。镜像列是历史表子集 → 统一写 `agent_event_history`（`on_conflict_do_nothing` 幂等，同 ADR-008 语义），删镜像表/模型，迁移 0024 drop。
3. **单一 MODEL_NAME vs 分档（M07 B5）**：`_EnvModelGateway` 全档共用一个端点。本轮以 `model_providers.yaml` + `ProviderRegistry.resolve(tier)` 替换；env 三件套保留为**单 provider 等价展开**兼容入口（内部归一为同一 registry 结构，非双 adapter 轨道），决策登记进 M20 设计文档。
4. **视觉（已接）**：`ask_vision` 单一出口走 `ModelGateway`（缺口文档证实逐跳完整），随分档网关自动获益；resolve 阶段校验 `vision=true`。
5. **L2/L3/L4（本轮接线）**：`build_validator` 现不传三端口 → 生产恒走默认确定性兜底（设计允许的生产兜底，非测试桩）。M20 实现 HTTP Embedder / Gateway L3 / Gateway L4，配置齐才注入（无 key → 默认兜底 + 告警），M06 缺口文档 M1-M3 转"已接线（待真端点验收）"。
6. **M10 embedding/rerank（本轮接线）**：`EmbeddingPort`/`RerankPort` 实现注入，配置齐 → `vector_available=True` + `_SNAPSHOT_VERSIONS` 真实版本；无配置保持 BM25 降级。
7. **NER（ADR-019，占位）**：定义 `NerPort` + HTTP 实现；无端点不注入，功能缺口登记 Open。
8. **Responses wire（维持 v1.4 占位）**：设计本轮只冻结接口；chat_completions wire 已满足"填 base_url/api_key/model 即用"。登记 Open。
9. **provider_switch 留痕（本轮落表）**：0025 建表 + 只追加 store + 审计钩子；切换状态机推进逻辑/影子/灰度等真实供应商与 M18/M10/M19 联动，登记 Open。
10. **cost_per_1m 消费（登记缺口）**：M07 `accrue` 只记 token 不计金额；单价来源落 yaml 后由 M07 接线（不本轮改 M07 计价）。

## 影响面

- 新增：`packages/agent_core/model/providers/`（protocol/registry/adapter_openai_compat/fallback/embedding/ner/health）、`infra/deploy/model_providers.yaml`、`packages/contracts/model_providers.schema.json`、迁移 0024/0025、`services/guardrails/gateway_ports.py`、`docs/modules/M20-模型依赖与测试缺口标注.md`、runbook 两篇。
- 修改：`deps.py`（gateway 分档装配）、`worker.py`（validator 三端口 + 检索端口注入）、`trace.py`/`models.py`（镜像收敛）、`retriever/ports.py`（NerPort）。
- 测试：unit（registry/fallback/embedding/L3/L4/契约同步）+ integration（provider_switch 真 PG）+ 既有测试回归。

## 验收口径

- 真环境 `pytest -q` 全绿（基线 1057 passed + 新增）；pyright 0 errors；ruff 全绿；`pnpm contracts:check` OK；source_purity --strict rc=0。
- 无真实模型端点时：LLM 主链 fail-fast（env 兜底入口）/ L2·L3·L4·embedding·rerank·NER 走设计允许的确定性兜底或降级，不造假；缺口文档逐项登记。
