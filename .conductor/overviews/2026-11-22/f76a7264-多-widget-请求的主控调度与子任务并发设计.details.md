# 2026-11-28 0-LLM v2 怀疑者审计详情（n_audit）

> 4 个只读 Explore 并行审计产出汇总。范围：N1–N7 全模块。行号均为当日工作区实测。

## A. 解释器/意图级联（N4/N5/N6）

- **勘误**：`intent_cascade.py` 在 `services/guardrails/` 根目录（非 interpreter/ 子目录）。
- D1【N4·半实现】modify 0-LLM 重成包管线已存在（channel.py:167-200 → resolve_target/merge_rework_slots/rework），但入口词表分裂；`is_modify_intent`（intent_cascade.py:83-94）唯一消费者是 validate_chain.py:331 的 grid_optional，从未参与路由。
- D2【N4·不符】guard 判修改、解释器编成新建：「把 2x2 时钟加上秒数」guard 命中，解释器 `_LOCAL_INTENT_MODIFY`（rule.py:105）无"加上"，`_PLACE_AFTER_ANCHOR`（constants.py:126）命中生成模式 → WIDGET_GENERATION → 走新建。
- D3【N4·不符】解释器要求 modify 必带 grid（rule.py:311-314），无 grid 修改请求 0-LLM 不可达；而 merge_rework_slots（rework.py:43-44）已支持 grid 继承。
- D5【不符】`_WIDGET_ANCHOR`（constants.py:123）含 时钟|闹钟|待办|任务|清单，但解释器词源 `WIDGET_ANCHOR_PATTERNS`（constants.py:51-55）不含 → 「做一个 2x2 数字时钟」anchors 空 → clarification → llm-only。v1 矩阵 llm-only 根因，至今未扩。
- D6【N5·未实现】审美词（清新/好看/可爱）识别零命中；`_COLOR_QUALIFIERS`（compiler.py:69）的"高级"只是 style 限定词非修饰标记。
- D7【N5·未实现】混合管线（0-LLM 底稿→LLM 修饰→重过门禁）不存在；唯一 LLM 触点是门禁失败返工 try_bound_rework（rework.py:67-92）。
- D8【N5·未实现】二次修改转 LLM 计数不存在；version_count（bundles/service.py:273）只用于日志。
- D9【N6·未实现】主观/外部素材主动降级判定不存在，只有被动 fallback。
- D11【附注】L1 级联只产 GENERATION/OUT_OF_SCOPE，永不产 WIDGET_MODIFY。
- 词表对比：guard 词表（把|将…改成/改为/换成/加上/加个/去掉/删掉/移除）与解释器词表（改成/改为/改一下/改下/改掉/修改/更换/换成/调整/重做）交集仅 3 动词。rule.py:102-104 有 ADR-022 泛动词误判前科，并集需保留分句/结构约束。

## B. 确定性编译/渲染（N3/N5-二级/N1）

- 差异1【N3·未实现】CSV rows/columns 进 slots（rule.py:261-264,357）但 compile_spec 只消费 5 槽（compiler.py:87-96），数据成分映射断裂在 compile_spec。
- 差异2【N3·未实现】JSON/主色→主题：palette 槽无人消费；render_tsx 不读 spec["style"]（compiler.py:216-254）；无 tool.json.* 工具。
- 差异3【N3·未实现】文本规格→spec：text 槽不消费；_color_to_hex 非颜色返回空。
- 差异4【半实现】embed_assets 仅图片（compiler.py:175-176 白名单），CSV 工具链只回 extracted 无 derived ref（capabilities.py:448-462），结构性缺口。
- 差异5【半实现】"内容区"占位仍存活：compiler.py:53-54 未知特征默认占位；_FEATURE_RENDER 仅 6 族。
- 差异6【N5-二级·未实现】layout_slots 恒产单 slot "main"（compiler.py:125），schema additionalProperties:false（widget_spec.schema.json:32-48），render_tsx 只读 layout[0]（:219-221）→ 分段修饰需 schema+编译+渲染三层齐改。
- 差异9【不符·隐藏】运行时 props.data 无供给方：bundles/api.py:204-208 不传 props → items 恒 [] → 表格永远渲染不出。
- 差异8【N1·未实现】视频循环/次数限制：工具层/spec 层（capabilities 枚举只有 6 值）/渲染层三层全缺。
- 结论：当前是"单 slot+单模板+图片 data URL"最小闭环。

## C. 附件工具/能力注册（N2/N3）

- 注册管线健康：REGISTRY（tools/registry.py:52）→ register_capabilities（capabilities.py:570-648, freeze:648）→ deterministic_runner.py:85 load_fn → rule.py:249-251。
- 已有：图片 crop/ocr/inspect/understand；视频 probe/frame_at/keyframes/clip/frames_ocr（5 工具已在确定性通道注册——v2 文档"视频无封装"已过时）；CSV parse/schema/filter/sort/select/aggregate/stats 7 工具；text parse/extract_fields/stats/clean/chunk。
- 缺失：视频循环元数据、播放次数限制、图片缩放/占位工具、JSON 校验工具、文本摘录未注册（real_processors.py:213-232 存在但未包成能力）、编码检测恒报 utf-8（media_processors.py:436）。
- **映射表缺口（capability_planner.py:62-80）**：16 工具在映射、27 工具在注册；tool.video.clip 已注册但零信号可达；`_ATTACHMENT_PREFIXES`（:22-23）含死前缀 "vision." 缺 "tool.vision." → vision 工具全部漏出 catalog；kind_allowed（:139-144）同前缀错 → tool.vision.locate 永远被滤掉。
- **参数解析缺口（:92-120）**：csv.filter 必填 op 无解析、vision.locate 必填 target 无解析、csv.sort/select 必填 field 无解析、frames_ocr 无秒数兜底 → 真 invoke.load 下 pydantic 校验必炸且 execute_chain 无 try/except（对比 attachment_planner.py:141-146 有降级纪律）。单测全用 fake_load 从未暴露。
- **键白名单漏键（rule.py:261-264）**：frames/frame_count/duration_s/results/elements/lines 等产出全部静默丢弃。
- 本地 kNN 层（local_model.py:152-228）完全不处理附件。

## D. 返工/通道/提示词/前端（N4/N5/N7/N1）

- N4 管线本体已接通（v1"生产零消费者"疑点解除）：唯一生产链 dispatcher.py:1260→deterministic_runner→channel.py:167-200。歧义→target_choices→dispatcher.py:583-610→ASK_USER 事件（dispatcher_events.py:49-66）已实现。
- N5 全缺：无审美词识别、无底稿传递（model_ports.py:51-55 user 消息只有 spec+gate_failures+description）、无分段、无修改次数判定。
- N7：SYSTEM_CONTRACT_TEXT（slots.py:25-36）仅 12 行信封契约，版权/隐私/合规 0 条；_REWORK_SYSTEM（model_ports.py:21-26）同裸奔；单测 test_adr021_llm_artifact_loop.py:77-82 无风险词断言。
- N1：取消=仅 DB 状态翻转（server.py:777-784），orchestrator 零 CANCELLED 中途检查、INTERRUPTED 事件零发射；question 事件化主路径已通，3 处旁路未事件化（validate_chain 挂起 dispatcher.py:779-782、子任务澄清 dispatcher.py:1294-1299→S39 挂起根源、LLM 最小帧 run.py:530）；前端无上传 UI（apps/web/src 零命中），刷新不恢复澄清卡（SessionPage 不消费快照 evidence_ref）。
- fan-in：部分失败=COMPLETED+notice 已固化（coordinator.py:42-55），S39 会话无限挂起无通知。

## 修复优先级（n_green 依据）

1. N7 提示词（slots.py + model_ports.py + 单测断言）——最小。
2. N4 词表统一：constants.py 单一事实源 MODIFY_INTENT_PATTERNS（并集+分句约束），改 intent_cascade.py:83-94 与 rule.py:105；rule.py:311 放行门放宽 modify 无 grid；constants.py:54 补 时钟|闹钟|待办|任务|清单。
3. N6：rule.py interpret 前置主观/外部素材词表 → InterpretResult.fallback("SUBJECTIVE")。
4. N5：SlotFill 加 needs_polish；channel compiled 产底稿 tsx 后走修饰端口（对齐 try_bound_rework 信封+门禁模式）；version_count≥2 直 llm_fallback；二级分段=多 slot（schema 放开+compile 产多 slot+render 遍历+tsx 区间映射）。
5. N3/N2：compile_spec 消费 rows/palette/text → data_contract/静态数据/style；render_tsx 表格成分+props.data 运行时供给（api.py 内联）；embed_assets 放开文本类；planner 补 clip/aggregate/parse 信号+参数解析+try/except；补缺失工具（循环元数据/次数/JSON 校验/文本摘录）。

## 同会话无限对话改造 · 摸底记录（2026-11-30，n02-S2-investigate）

已核对文件与发现（任务书描述 vs 代码，全部一致或标注出入）：
1. `sessions/service.py:192-194` submit_message 只收 DRAFT/COMPLETED/FAILED ✔；`:401` cancel 置终态 ✔；已有 `submit_revision`（AWAITING/PAUSED/RUNNING 重入）可复用为续做重入路径。
2. `dispatch/write_back.py:201-207` 只防"已 CANCELLED"不防"已属新 run" ✔（竞态守卫落点确认）。
3. `interpreter/rule.py:104` 继续词族、`:118-132` 显式槽位正则、`constants.MODIFY_INTENT_PATTERNS` 单一事实源 ✔。
4. `deterministic/channel.py:553` 修改/继续只定位已完成 bundle（resolve_target/parse_target_hint），`:650` mime 静默推断用途 ✔。
5. `orchestrator/cancel.py` run_id 级 Redis 键 TTL 1h ✔；`dispatcher.py:469-477` checkpoint 重掷派生 run_id + gate_feedback 先例 ✔。
6. **出入①**：FactSummary 实际在 `services/orchestrator/memory/fact_summary.py`（build_fact_summary:82）+ `ports.py:220` FactSummaryStorePort + PG 模型 `models_fact_summary.py:19`——非任务书所写 packages/agent_core。
7. **出入②**：`packages/agent_core/context/budget.py` ContextBudget 五槽=contract/catalog/retrieval/attachment/memory 比例配额（非"任务书槽"已存在，需新增槽）。
8. `interpreter/router.py` 三层骨架已在：rule→local kNN→cloud 仅标注（fallback 由调用方接 run()）——P1 cloud FC 兜底落点=第三层接 gateway cheap tier。
9. `interpreter/local_model.py` kNN=OnnxEmbedder(MiniLM 量化 ONNX)+samples.json 57 条，`_SHARED_WEIGHTS` 模块级共享——退役删除清单确认。
10. `capability_planner.py` 附件前缀 tool.image/video/text/csv/attachment + REGISTRY 单一事实源；tool.vision.* 已排除。
11. 前端 `SessionPage.tsx:229` 澄清卡已有选项按钮/文本输入，question_kind 未区分渲染——选任务/附件角色卡需扩展。
12. `migrations 0015` generation_task 表已有 description/attachment_ids/reason_code/evidence_ref/current_bundle_ref/turn/last_turn_index——任务书落库可加列 task_brief 或独立表（ADR 拍板）。

## 同会话无限对话 · 影响链推演到收敛（2026-11-30，n09-CHAIN）

链1 状态机重入（一阶：service.py:192-194 可重入集合+cancel 置终态语义改写）→（二阶：write_back.py:201-207 run_id 竞态守卫；submit_revision(AWAITING/PAUSED/RUNNING) 与 submit_message 关系核对——续做走 submit_message 新任务，澄清重入走 submit_revision 不动）→（三阶：cancel.py Redis 键按新 run_id 天然隔离；频控计数存 Redis(session_id:task_id) TTL 跟会话；AWAITING+新意图=取消澄清 question 状态重路由——落 dispatcher 分支）。收敛依据：cancel 键 run_id 级已核实，无其他消费 CANCELLED 终态的路径（grep 会话状态消费者仅 write_back/前端禁用逻辑）。

链2 任务书落库（一阶：task_brief 表+端口写入）→（二阶：任务创建入口收敛核实——dispatcher 直路/扇出子任务/恢复重掷三处入口都落库；合并器读"目标任务链最新行"）→（三阶：ContextBudget 注入任务书槽；resolve_target 扩任务行定位消费同一端口；eval fixture 直接构造行）。收敛：任务创建唯一入口在 orchestrator/tasks service（扇出与直路都经它），单点接线。

链3 解析层替换（一阶：LocalExtractorInterpreter 同 Protocol 取代 LocalModelInterpreter；router 三层第三层接 gateway cheap tier）→（二阶：channel.py InterpreterRouter 注入点同步；capability_planner 拆前置+attachment_ops schema；question_kind=attachment_role 新值进 contracts）→（三阶：eval_zero_llm 口径——kNN 退役后 b1b2 样本由 extractor 消费，门禁阈值不变；tests/support fake 注入替换）。收敛：interpreter Protocol 消费者仅 router+channel 两处（已 grep 核实），无其他实现者需同步。

链4 契约（enums.source.json 单点→gen:all 四源同步→contracts:check）：新增 node_type/question_kind/importance/task_brief schema/attachment_ops 全走既有机制，无手工源（openapi/schema/ts 均生成物）。收敛。

链5 追踪（一阶：server.py:666 HTTP_ENTRY 根 span）→（二阶：interpreter/channel/dispatch/write_back 补 span，parent_span_id 从 ContextVar 层级传递）→（三阶：span_sink 落值；traces/router.py 查询 API 扩参数；前端 trace 列表页消费同一 API）。收敛：traces 读 API 已有四端点先例，扩展无新机制。

链6 测试面（38+ tests/unit 由 contracts/interpreter 接口联动）：kNN 删除影响 test_v3_interpreter/local_model 相关测试与 ADR-022 验收口径——按 ADR-028 退役语义同步改写测试而非保留双轨；run_scenarios 新场景 5 类扩展；realmodel 前必须停生产 worker。

## T1 设计 · 任务书 schema + 迁移方案（2026-11-30，n11）

**契约**（enums.source.json 新增枚举，gen:all 四源同步）：
- `QuestionKind`: slot/intent/target/session_query/cancel + 新值 select_task（选任务澄清）/attachment_role（附件角色澄清）
- `TraceNodeType`: HTTP_ENTRY/INTERPRET/PREPARE/CLARIFY/RESOLVE_TARGET/DISPATCH/CALL_MODEL/LOAD_CAPABILITY/REPAIR/WRITE_BACK/COST/TERMINAL
- `SpanImportance`: P0/P1/P2
- `BriefKind`: initial/merged/continuation；`BriefTaskType`: create/modify/continue/cancel/query
- `AttachmentRole` 扩 config/ignore 两值（任务书 role:data|style|config|ignore 映射既有 data_source/style_reference）
- 新文件 `packages/contracts/task_brief.schema.json`：brief_id/task_id/session_id/kind/task_type/parent_brief_id/source_description/slots/attachments[{id,role?,confidence?}]/target{task_id,bundle_ref}?/interp_context/failure_summary?/created_at

**迁移 0028_task_brief**：表 task_brief(id PK, task_id, session_id, kind, task_type, parent_brief_id?, source_description, payload JSONB 完整任务书, created_at) + 索引 (task_id)/(session_id,created_at)；append-only 靠"只 INSERT 无 UPDATE 路径"（代码纪律+单测锁定）。generation_task 表不动。

## T2 设计 · 状态机改造点清单（2026-11-30，n14）

1. `service.py submit_message` 可重入集合：{DRAFT,COMPLETED,FAILED} → {DRAFT,COMPLETED,FAILED,CANCELLED,AWAITING_INPUT}。CANCELLED=ADR-028 决策1（推翻 ADR-009 v0.3）；AWAITING_INPUT=决策7（新意图优先，澄清被放弃，clarify_answer 不清、pending 问题随状态离开 AWAITING 自然失效）。RUNNING/PAUSED/VALIDATING 仍拒（走 submit_revision）。docstring 同步。
2. `write_back.py` 竞态守卫：write_back() 入口（终态分支前）读 row_now，校验 `row_now.run_id == state.run_id`——不一致（旧 run 迟到回写）只写审计 decision=STALE_WRITE_BACK_SKIPPED（新增 AuditActions 常量）不覆盖状态；CANCELLED 且 run_id 一致 → 保持既有"keep CANCELLED"语义。守卫同时保护 fail/complete/awaiting 三路。
3. 频控（同任务续做 ≤5 次）落点在 T3 续做路由（定位后计数 task_brief continuation 行），T2 只留状态机本体。

## T3 设计 · 续做路由（2026-11-30，n17）

1. **TaskBriefStore**（services/orchestrator/tasks/brief_store.py）：TaskBriefData + Port(append/latest_for_task/count_continuations/has_for_task) + PgTaskBriefStore（append-only，on_conflict_do_nothing）；brief_id=f"brf_{task_id}"（每任务一份，幂等）。
2. **channel.py WIDGET_CONTINUE 任务行路由**：task_locator（TaskStorePort.list_by_session 适配）定位 DONE/FAILED/CANCELLED/AWAITING_INPUT 任务行；多候选无法消歧 → question_kind="select_task" 澄清（choices=任务列表 state/description/failure_summary/created_at）；单候选 → 读 latest brief → ctx.task_type="continue"、ctx.target={task_id,bundle_ref,failure_summary,brief}；FAILED 目标 failure_summary=reason_code（LLM 结构化）+ failure_reason_text 文案（人类可读）。频控 count_continuations≥5（MAX_CONTINUATIONS_PER_TASK）→ continue_limit 澄清。MODIFY 保持 bundle rework 优先，bundle 空+任务行在 → 任务书合并重跑同路径。
3. **dispatcher 直路任务落库**（任务创建时机前移）：_drive_run route 后，task_id 缺失且 interp_context 非空 → create_many 一行 generation_task + 写回 task payload；brief_store.append kind=initial（幂等 has_for_task）；ctor 增 brief_store。
4. **失败人类可读透出**：dispatcher_events 增 make_notice_event_emitter（kind=notice）；continue 命中 FAILED 目标时 emit failure_reason_text。
5. ReasonCode→文案映射 failure_reason_text 落 services/guardrails/constants.py（词表单一事实源惯例）。

## T4 设计 · 任务书合并器（2026-11-30，n20）

新文件 `services/orchestrator/tasks/brief_merge.py` 纯函数 `merge_brief_payload(target_payload, new_description, new_slots, new_attachment_ids) -> JsonObject`：
- 规则1 覆盖同名槽位（new 非空则覆盖 target.slots 同名键）；规则2 未知槽位追加（同一次遍历天然满足）；规则3 附件引用去重保序（target payload attachments + new ids）；规则4 目标引用继承（payload.target 原样继承）。
- 幂等：同输入两次合并结果一致（覆盖+去重天然幂等）；append-only：不改入参，返回新 dict（写库时派生 kind=merged/continuation + parent_brief_id）。
- 接入点：dispatcher._ensure_task_row——ctx.task_type=continue（modify 任务书回退同）且 ctx.target.brief 存在时，写库 payload=合并结果（kind=continuation，parent=目标任务书 id），频控计数随 kind=continuation 行数生效。

## T7 设计 · cloud FC 兜底（2026-11-30，n29）

- 新 `services/guardrails/interpreter/cloud_fc.py` CloudFcInterpreter：构造注入 ModelGateway（鸭子协议，复用 gateway cheap tier——熔断/计费/追踪全继承）+ 频控（每会话 max_calls_per_session=5，键=fields.session_id 或全局；进程级，超限直接 fallback 不调云）。interpret：system=JSON 信封契约（intent+instances[].slots+missing_slots+confidence，禁 markdown 围栏）→ complete(tier="cheap") → 剥围栏 json.loads → intent 白名单校验（非法=SCHEMA_MISMATCH fallback）→ GENERATION 无 grid 不推断（补 missing grid → clarification，D-6）→ 槽位白名单过滤。
- Router 第 3 层从"只标注"变实调：ctor 增 cloud_fc，未注入保持原 fallback（诚实降级）。
- channel/runner 接线：run_deterministic 增 cloud_fc 透传；build_deterministic_runner(gateway=None)；worker 传 deps.model_gateway。
- ADR-028 决策10 语义修订（0-LLM=不调云端大模型 API，本地小模型允许）已落 ADR-028。

## T8 设计 · GLiNER 本地抽取层 + kNN 退役（2026-11-30，n32）

- 权重：onnx-community/gliner_multi（mDeBERTa multilingual）int8 ONNX，经 hf-mirror 下载 infra/models/gliner/v1/（env WIDGETPILOT_GLINER_PATH）。缺权重/加载失败 → LAYER_UNAVAILABLE 诚实降级（ADR-022 同款 fail-safe，链路跳 cloud FC）。
- 统一管理器 `services/guardrails/interpreter/model_manager.py`：懒加载单例/内存上限记录/失败降级/健康探活 health()，禁各模块自加载。
- `local_extractor.py` LocalExtractorInterpreter（同 Interpreter Protocol 取代 kNN）：意图=确定性词族级联（WIDGET_*），槽位=GLiNER schema 绑定实体抽取（标签=类型/宿主/内容/风格/交互/结构/数据源）→ 槽位白名单 + grid GridSpec 校验 + 值 token 边界校验（对齐 ADR-022 防线）→ 置信度=实体均分，低置信→clarification。
- 退役删除清单：`LocalModelInterpreter`/`OnnxEmbedder`/`samples.json` kNN 样本库/`WIDGETPILOT_SLOT_TAGGER_PATH` 装配——channel/eval_zero_llm/router 消费点同步替换；test_v3_interpreter kNN 专属测试改写。

## T12/T13 收口记录（2026-11-30）

- 真实 E2E：S53-S57 五场景真跑 PASS（真模型/PG/Redis/SeaweedFS/迁移 0028 已应用）；任务书 continuation 落库与 DISPATCH 层级树均 DB 实证。
- 四评测门禁全过：eval_parse 0.70≥0.60 / eval_context / eval_target_locate / eval_trace。
- 事故记录：git checkout 误回滚未提交 dispatcher 改动→全量重放恢复（1251 passed 复验）→**当次提交 4ff771d**。纪律强化：T 大节点完成即 commit。
- 提交：4ff771d（T1-T11 全量）。ADR-028 实现记录（含偏差与 Open 项）已落 docs/设计决策总集.md。

## 评审收口（n50-n53，2026-11-30）

- 七维+红队独立评审（子代理实测复现）：B1 续做 brief 形状（payload 内层档案被合并器读空）→ 修复=channel 展平 payload；B2 cloud FC 频控 fields 恒空退化为全局 → 修复=传 session_id；Should：-gN 判定收紧 re.fullmatch、档案写库 try 隔离（PG 抖动不阻断主链）。修复提交后 1251 passed + eval_target_locate PASS。
- **Open（显式遗留）**：B3 task_brief.schema.json 与写入端形状互斥（required 含顶层 slots/interp_context；brief_id 模式不含连字符）——下次会话用 `pnpm contracts:check` 收口（schema 或写入端二选一对齐）。Should 未修：cloud_fc._call_counts 无界+异常不退额度；local_extractor MODIFY/CONTINUE 抬置信度语义。
- verify-cards ok=true（refs=25/slices=26/errors=[]）。

## Open ①-⑤ 收口（2026-11-30 第二批）

- ①B3：task_brief.schema.json 重写为**行形状**（TaskBriefData 列 + payload 双变体：initial=裸 interp_context / merged|continuation={description,slots,attachments,target}），brief_id pattern 放宽连字符；t1 契约测试改为双变体样本校验；`pnpm contracts:check` drift=[]。
- ②：CloudFcInterpreter 有界计数（_MAX_TRACKED_SESSIONS=1024 淘汰最早）+ gateway 异常退额度（失败不消耗预算）+ 异常诚实降级 LAYER_UNAVAILABLE。
- ③：local_extractor MODIFY/CONTINUE 置信度如实上报（删 max(confidence,0.5) 抬分），低置信放行带 evidence 标记。
- ④跨会话续做：PgGenerationTaskStore.list_by_user（join sessions.user_id 租户过滤，来源会话最近优先）+ adapter/channel list_by_user 鸭子探测（本会话无候选才放宽）；target/choices 带 source_session_id+cross_session；评测 E7（跨会话）/E8（同会话优先）过。
- ⑤TraceListPage：?view=traces 路由；GET /api/traces 六条件筛选 UI+列表+详情跳转；trace-list-utils 纯函数（查询构造+归一）3 测试过，tsc rc=0。
- 验收：1251 passed+1 skipped / ruff 绿 / eval_parse 0.70 / eval_target_locate E1-E8 PASS / 前端 16 pass。
