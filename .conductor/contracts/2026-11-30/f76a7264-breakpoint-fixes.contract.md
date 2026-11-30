# Change: f76a7264-breakpoint-fixes-observability / 2026-11-30 / draft

## Why
按 02 文档逐模块审计发现 7 处功能断点（探索代理 very thorough 审计 + 人工核实）：
- **C1（P0 回归）**：ADR-012 turn-edit 分叉入队 payload 缺 trace_id，dispatcher `_task_str(task[trace_id])` KeyError fail-fast（fields.py:26-31 无兼容回退）→ 任务永久卡 PEL 且连续喂熔断失败计数（worker.py:551）——三处生产入队点（server.py:671/731、fanout_planner.py:214）中唯一漏改。
- **C2**：澄清重入对同一 run_id 新生成 trace_id，恢复续跑的 span/事件归到新 trace，原 trace 缺后半段（与 dispatcher"意图/护栏/模型/终态同 trace"口径矛盾）。
- **C3**：TURN_EDIT_FORK 审计 trace_id=task_id，trace 维度失真。
- **A1**：EmbeddingPort 注入未消费（service.py `_embedding` 赋值后零读取）+ worker.py:287 `vector_available=embedding_cfg is not None` 说谎（声称向量可用但无向量路，degraded=false）——与上轮 RerankPort 同款闲置接线。真实向量召回需语料级向量存储（M20 O8 工程），本轮不做。
- **B1**：CachedModelGateway 双重包装（deps.py:379-383 无条件包全量 gateway + worker._cached_model 再包）且 deps 层不识别 WIDGETPILOT_PLAN_CACHE=off——违背 ADR-025"只包规划端口（plan/意图级联）"口径，off 门控失效。
- **B3**：_EnvModelGateway（env 三件套兼容入口）不回填 provider/latency_ms → 走该路径时 CALL_MODEL span 的 provider=""、latency_ms=0（可观测收口半截）。
- **C5**：检索槽调用链无异常兜底（slots.py:182 retrieve() 裸调；HttpReranker/S3 读回端点故障沿 CoreError.infra 上抛）→ 检索是增强槽，端点故障不该炸整个生成任务。

## Delta
- `services/control_plane/turns/branch.py`：fork 前生成 `trace-{uuid12}` 写入 payload（对齐 server.py:671 格式）+ 审计带真实 trace_id
- `services/control_plane/turns/pg_branch.py`：record() 加可选 trace_id 参数（缺省回落 task_id，向后兼容既有调用）
- `services/control_plane/api/server.py`：澄清重入入队前按 session/run 反查 trace_span 最新 trace_id 继承，查不到回落新建
- `services/orchestrator/worker.py`：embedding 端口不构造（HttpCorpusEmbedder 无消费点不构造，O8 登记不变），vector_available=False 恒定；L3/L4 意图级联改走 _cached_model()（对齐"只包规划端口"口径）
- `services/orchestrator/deps.py`：移除 build_deps 全量 CachedModelGateway 包装（缓存只保留 worker._cached_model 单层，off 门控生效）；_EnvModelGateway 回填 provider/latency_ms（monotonic 计时 + dataclasses.replace）
- `services/retriever/service.py`：search()/retrieve() 兜 CoreError.infra → 审计留证 + 返回 degraded 空结果（不编造），端点故障不再上抛炸生成
- 测试：新增 tests/unit/test_breakpoint_fixes.py（C1 payload 字段/C3 审计 trace/B1 单层包装+off 门控/B3 回填/C5 降级护栏），既有测试语义不破坏

## Invariants
- dispatcher trace_id KeyError fail-fast 纪律不变（修的是入队缺字段，不是放宽消费端）
- 生成主循环绝不缓存（run.py stream=True 路径不经 CachedModelGateway）不变
- 检索失败降级只省槽不编造（A17）；CoreError.business 仍上抛（契约违例该炸就炸），只兜 infra 类
- 无 fake：embedding 端口不构造 ≠ 造假向量；O8 缺口登记语义不变
- PEL 重投同 run 缓存命中语义不变（键含 run_id）
- 未提交的 32 文件遗留变更（trace_id/op_timing/prompt caching/notice_sink 收口）随本修复同提交，先全量回归后落盘

## Affected
- services/control_plane/turns/{branch.py,pg_branch.py}、services/control_plane/api/server.py
- services/orchestrator/{worker.py,deps.py}、services/retriever/service.py
- tests/unit/test_breakpoint_fixes.py(新)
- docs/设计决策总集.md（ADR-027 简条：断点修复与缓存口径对齐）、docs/全链路图集.md（变更记录#10）、docs/面试准备/02（M8/M14 断点状态更新）

## Acceptance
- RED→GREEN：pytest tests/unit/test_breakpoint_fixes.py 全绿
- 全量单测 ≥1188 不回归（含遗留 32 文件变更的既有测试）
- ruff + contracts:check drift=[] + source_purity --strict rc=0
- review_gate Blocker=0 + commitment_ledger check --strict rc=0
- 真实环境（SILICONFLOW_API_KEY env + podman 全栈，停生产 worker）：tests/realmodel 真跑通过，覆盖上一轮 retriever rerank 接线（HttpReranker 真调 /rerank）与本轮 C5 降级护栏；实测结论写 Open（prompt_caching 是否回报 cached_tokens）
- 文档同步完成

## Open
- C4：队列消费热路径（XREADGROUP/reclaim/XADD）零打点——登记，本轮不改
- B2：yaml prompt_caching 全 none（生产缓存命中日志恒不触发）——真实环境实测 cached_tokens 回报后决策，机制已就绪
- A2：capability.py 六项白名单死代码（生产走 capability_guard）——技术债登记
- A3：EvalReportSinkPort 无生产者——维持 Open
- O8：语料级向量存储+embedding 消费点——M20 工程登记（本轮 A1 只做诚实降级）
