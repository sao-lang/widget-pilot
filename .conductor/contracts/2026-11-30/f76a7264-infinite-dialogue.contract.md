# Change: f76a7264-infinite-dialogue / 2026-11-30 / draft
## Why
用户要求把 WidgetPilot 改造成同会话无限对话：失败/取消的任务都能在后续对话中被继续完成。当前 CANCELLED 是会话级终态，下轮发消息直接 400；"继续"只认成品 bundle；任务书（interp_context）不落库导致续做拿不到档案；失败原因无反馈回路；解析靠正则覆盖面窄。目标是把终态从会话级降级为任务级，对话上下文永不因单任务结束终止（对齐 coding agent 会话模型）。

## Delta
相对基线 e09d8db（2026-11-30）：
- 新增 `task_brief` 独立表（PG 迁移）：任务书结构化 JSON append-only 落库，合并结果指向父任务书，任务创建时落库
- 新增 任务书确定性合并器纯函数（覆盖同名槽位/追加未知槽位/附件去重/目标继承）
- 新增 解析三层降级链 `rule→local extractor→cloud FC`（contracts 增 attachment_ops schema / node_type / question_kind 新值 / importance）
- 新增 CANCELLED 重入：`submit_message` 接受 CANCELLED；write_back 回写前 run_id 一致性守卫
- 新增 附件澄清协议：question_kind=attachment_role 逐附件反问，CSS/JSON 角色澄清
- 新增 会话级 compaction（确定性模板摘要优先）+ ContextBudget 任务书槽（五槽扩六槽）+ FactSummary 失败/取消条目
- 新增 本地抽取层 GLiNER（统一管理器懒加载）+ 云端 FC 兜底（复用 gateway cheap tier）
- 新增 全链路 span 补齐（HTTP_ENTRY 根/parent_span_id/importance 三级）+ 跨会话 trace 查询 API + 前端 trace 列表页
- 新增 前端：澄清选任务 choices/attachment_role 确认/任务面板/失败原因会话流
- 删除 `LocalModelInterpreter`（kNN，因 `LocalExtractorInterpreter` 取代而消失）
- 删除 `OnnxEmbedder`（kNN 唯一依赖，因 kNN 退役而消失）
- 删除 `services/guardrails/interpreter/local_model.py` 的 samples.json 57 条样本路径（因本地抽取层取代）
- 约束 `services/control_plane/sessions/service.py` submit_message 可重入集合从 {DRAFT,COMPLETED,FAILED} 扩为 {DRAFT,COMPLETED,FAILED,CANCELLED}
- 约束 附件工具链从 `interpreter/rule.py` interpret 内联（:289-342）拆为前置+attachment_ops 确定性执行

## Invariants
- 不许破坏：单一生成链路（ADR-024 v2）——CONTINUE/MODIFY 与新增共用 run() 主链路，禁止旁路/专用编译器
- 不许破坏：任务书 append-only——绝不 UPDATE 旧行；task_turn/fact_ref 版本链可追溯惯例
- 不许破坏：0-LLM 语义修订后的边界——0-LLM 指"不调云端大模型 API"，本地小模型允许（U-3）；确定性保留分支 rejected/clarification 不产代码
- 不许破坏：契约门禁——enums.source.json 单一事实源，改契约必 pnpm gen:all + contracts:check
- 不许破坏：现有 trace 惯例——trace_id 必带、CALL_MODEL 回填、op_timing.slow_redis_op、PG 慢查询 listener
- 不许破坏：FastAPI 返回 `-> Any`、psycopg dict_row+cast、缺配置 fail-fast、沙箱常量在 WORKER_CODE 作用域内
- 不许破坏：eval_zero_llm/eval_recall/run_scenarios 既有门禁语义（正则守门职责回归零失败）

## Affected
- `services/control_plane/sessions/service.py`（状态机/重入集合）
- `services/orchestrator/dispatch/write_back.py`（竞态守卫）+ `dispatcher.py` + `dispatch/fields.py`
- `services/guardrails/interpreter/rule.py` + `constants.py`（守门员瘦身）+ `router.py`（三层接线）+ `local_model.py`（删）
- `services/deterministic/channel.py`（resolve_target 扩任务行定位/_target_summary/附件 mime 澄清）
- `services/orchestrator/tasks/`（任务书落库/父引用）+ migrations（新迁移 0016+）
- `packages/agent_core/context/budget.py`（六槽）+ `orchestrator/memory/fact_summary.py`（失败/取消条目）+ 会话 compaction（新模块）
- `packages/contracts/`（enums.source.json/node_type/question_kind/importance/task_brief schema）+ ts 同步
- `packages/model_gateway/`（cheap tier FC 兜底复用）+ `interpreter/router.py` 第三层
- 本地模型管理器（新：懒加载单例/GLiNER ONNX）
- `apps/web/src/`（SessionPage 澄清卡/任务面板/输入禁用 + trace/ 列表页瀑布增强）
- `traces/span_sink.py` + `traces/router.py`（层级化/importance/查询扩展）
- eval 脚本：eval_zero_llm（定位评测）/eval_context（新）/eval_trace（新）/解析 harness（新）
- 设计文档：docs/设计决策总集.md（ADR-028 新增；ADR-009/024 同步）、docs/全链路图集、面试准备三份、docs/runbook/local-full-stack.md
- （需 conductor 编排的影响面核实；文档条目在 S5 收尾核对）

## Acceptance
- 同会话 E2E：创建→取消→"继续做刚才那个任务"→澄清→重跑成功（run_scenarios 新场景 S5x）
- 同会话 E2E：创建→失败→"继续"→见失败原因→补充信息（含新附件）→合并→重跑成功
- 多任务会话："继续"触发澄清 choices 带任务列表（状态/失败摘要）
- write_back 竞态回归单测：旧 run 迟到回写不覆盖新任务会话状态
- 合并器性质单测全绿（四规则+幂等+append-only）
- `pnpm contracts:check` rc=0、drift=[]
- pytest 全量绿（当日实测，基线 1197+）；ruff 绿；pyright 无新增报错
- source_purity.py check --strict rc=0；removal_check 残留核对（kNN/OnnxEmbedder/local_model.py）
- eval_context 保留率=1.0；eval_trace node_type 齐全单根无孤儿；解析 harness ≥正则基线
- 真实 API E2E（SILICONFLOW_API_KEY + podman 全栈）：用户输入→接口返回全流程；GLiNER 本地推理 podman 通过
- 真实抓 prompt：6+ 轮混合操作后两级组装口径无噪声渗入
- 附件澄清：CSS/JSON 触发角色澄清；确认结果进任务书可追溯
- 目标 10 自查 10 条逐条留证；跨会话续做/P3 微调 Deferred 留证
- 文档同步：设计决策总集/全链路图集/面试三份/runbook 更新提交

## Open
- （已收口）4 项拍板点用户未答复，按任务书预授权采用推荐默认，落 ADR-028：独立 task_brief 表 / 续做频控 5 次·任务 / 确定性模板 compaction 保留 6 轮 / AWAITING 新意图优先重路由
- （Deferred）跨会话续做：定位按 session_id，future 放宽 user_id（留接口）
- （Deferred）P3 E2E 日志微调 GLiNER
- （Deferred）SLM 二次精抽：GPU 门控，无 GPU 环境跳云端 FC
- （Deferred）prompt caching 开启：等供应商回报 cached_tokens（机制即插即用）
- （Deferred）语义检索/retriever 语义化：本次只做任务行入词法检索池
