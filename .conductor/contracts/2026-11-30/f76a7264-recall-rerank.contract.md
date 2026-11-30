# Change: f76a7264-retrieval-recall-eval-rerank / 2026-11-30 / draft

## Why
检索质量当前无量化指标：hit@k/MRR 无任何实现（EvalReportSinkPort 定义了但无人产数）；`RerankPort` 协议已在 ports.py 定义、RetrievalService 也注入了 rerank 参数，但 `search()` 根本没消费它（闲置端口）；`search_in_memory` 的"rerank"阶段只是按 RRF 融合分排序截断（slots.rerank），没有任何查询-候选相关性信号参与排序。用户 2026-11-30 点名："召回质量评测 重排这两部分要怎么优化？按照 conductor 执行修改"。

## Delta
- 新增 `services/retriever/eval_recall.py`：纯函数指标 `hit_at_k` / `mrr` / `ndcg_at_k` + `evaluate_recall(dataset, rank_fn, k_values) -> RecallReport`（支持多排序配置对比：bm25-only / rrf / rrf+lexical）
- 新增 `packages/datasets/retrieval_golden.jsonl`：召回评测金样本（query/grid/widget_type/corpus 候选含注入质量分/relevant ids），自包含纯评测（不依赖 PG）
- 新增 `scripts/eval_recall.py` CLI：三配置指标对比表 + 门禁退出码（rrf+lexical 配置 hit@3 ≥ bm25-only 配置，且绝对值 ≥ 下限；下限可 env 覆盖）
- 新增 `lexical_rerank(query, fused)` 纯函数于 hybrid_search.py：查询-候选词法相关性（token+bigram 重叠）与 RRF 归一分加权融合，确定性、无外部依赖；`search_in_memory` 重排阶段改为——注入 RerankPort 则走端口（M20 cross-encoder 到位即生效），否则 lexical_rerank（保留 top-k 截断语义）
- 接线 `RetrievalService.search()`：把已注入的 rerank 端口传入 search_in_memory（修复闲置端口）
- 快照版本 `rerank: slot-score-v1 → lexical-v2`（I5 纪律：算法变更必须升版本）
- 新增 `tests/unit/test_retriever_recall_eval.py`：指标已知解断言 + 端口接线 + CLI 门禁

## Invariants
- 不改生成链路行为：M07 第 3 槽检索语义不变；rerank 默认确定性无外部依赖，无端点行为可复现
- 无端点不造 fake 向量/cross-encoder（M20 缺口登记不变，禁 fake 纪律不变）
- 快照可复现：同输入同输出；算法变更随版本升版
- eval 门禁风格与 eval_zero_llm.py 对齐：退出码拦截、违例逐条列出
- source_purity：纯函数进源码，测试桩只在 tests/support
- 语料数据全部来自数据集显式注入，不读生产 PG（评测与存储解耦）

## Affected
- services/retriever/{hybrid_search.py, service.py, eval_recall.py(新)}
- packages/datasets/retrieval_golden.jsonl(新)
- scripts/eval_recall.py(新)
- tests/unit/test_retriever_recall_eval.py(新)
- docs/全链路图集.md（图 0 接入点索引 F17、图 5/图 11 相关说明）
- docs/设计决策总集.md（ADR-026 简条：检索重排与召回评测）
- docs/面试准备/01、02（缺口状态更新：评测已实现）

## Acceptance
- RED→GREEN：`pytest tests/unit/test_retriever_recall_eval.py -q` 全绿（先红后绿）
- 全量单测基线不回归（当日实测数为准）
- `scripts/eval_recall.py` 退出码 0 且输出三配置指标表，rerank 配置 hit@3 严格 ≥ bm25-only 配置（优化必须可证明，不可证明即如实报告并回退）
- ruff + `pnpm contracts:check` 全绿
- `source_purity.py check --strict` rc=0
- review_gate Blocker=0
- 文档同步完成（图集 + 面试文档）

## Open
- 真实 cross-encoder rerank 端点：仍留 M20（本变更只接线端口，不实现端点）
- EvalReportSinkPort→M11 指标推送：本次不接（CLI 独立跑即可），留 Open
