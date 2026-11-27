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
