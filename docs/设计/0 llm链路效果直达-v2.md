# 0-LLM 链路 v2 需求与新会话交接（2026-11-28）

> **⚠️ 2026-11-28 当日二次拍板（已落地，见 ADR-024 v2 修订版）**：本文 N5 的
> 「0-LLM 先产 tsx → LLM 修饰（一级/二级/三级）」混合管线被推翻——**0-LLM 路径
> 完全不产代码**（compile_spec/render_tsx/返工③ 已删除），信息准备（解释/附件
> 工具链/修改定位/图片素材占位符）拼 prompt 交主 LLM 单链路生成。N5/N6 在新
> 架构下自然消解：审美/外部素材描述全部由主 LLM 处理，无需专门降级词表与
> 修饰分级；「二次修改转 LLM」恒成立。N7/N4/N2/N3/生成中取消/上传 UI/
> question 事件化均已落地。本文其余部分（现状基线/遗留清单）保留作历史参考。


> **用途**：新会话的完整交接文档。包含：v1 要求（`0 llm链路效果直达.md`）达成现状、现存问题清单、**用户新增需求（混合生成管线）**、验收场景、关键代码入口。新会话按此直接开工，不需要重读历史对话。
> **前置阅读**：`docs/设计/设计决策总集.md`（ADR-004/006/013/020/021/022/023）、`docs/真实环境测试/05-场景统计完整版.md`（40 场景实测数据）、`docs/runbook/local-full-stack.md`（本机全栈启动）。

---

## 一、现状基线（截至 2026-11-28，提交链到 b64690b，工作区干净）

### 已真实跑通（有 40 场景矩阵数据背书，勿重做）
- **0-LLM 直出管线**：rule 解释器（L1 语义族正则 + 本地 ONNX kNN 兜底，`services/guardrails/interpreter/`）→ SlotFill → `compile_spec`/`render_tsx`（`services/deterministic/compiler.py`）→ 四门禁 `validate_and_test`（静态/契约/Podman 沙箱/设备影响 ADR-023）→ `BundleService.assemble` 成包 → 控件墙 iframe 渲染（`/api/bundles/{id}/content` 内容下发端点）。
- **LLM 兜底物化闭环（ADR-021）**：模型输出 JSON 信封 `{"signal":"DONE","tsx":...}` → dispatcher 子任务/主任务终态接入 `llm_artifact_sink`（最小 spec→三门禁→真成包）→ 真实 bundle_ref；返工③有界一次（`GatewayReworkLLM`，含 spec 信封拆包/顶层键+style 子键/capability 别名收窄）。
- **多控件扇出（ADR-006）**：needs_planning 词表 → GatewayPlanLLM.plan → 子任务入队（共享 session_id，_FIELD_TASK_INDEX）→ 子任务只写 task_store（DONE 含 current_bundle_ref）→ `_fan_in_if_complete` 聚合（全终态才置会话终态；bundle 读 current_bundle_ref；全 DONE 无产物→FAILED 不假绿）。
- **附件**：上传校验（mime 白名单 text/csv+json+plain、image、video）→ RealProcessor（OCR/主色/文本摘录/CSV 解析，本地零模型）→ 洞察进 prompt「附件洞察」槽 → 消息描述驱动 role 重解析（`guardrail_adapter.reresolve_role_with_message`）→ role_patch_port 回写+补产洞察 → `embed_assets` 可把派生件嵌 spec（图片类已实证进 widget）。
- **修改定位**：channel 的 resolve_target/parse_target_hint/merge_rework_slots（唯一命中→重成包；多候选→target_choices 反问）；LLM 路径靠 FactSummary/会话结论槽+session_query 能力。
- **安全**：进护栏注入 8 条（S18 实测拦截）、L1 能力窃取一票否决（S20 GPS）、出护栏外联 URL 静态判据（dangerous_call.py）、沙箱 network=none+设备影响 D 阶段（ADR-023）。
- **环境**：podman PG/Redis + SeaweedFS(9000，MinIO 已归档不可用) + 本机 uvicorn/vite；真实 API=硅基流动（env 注入，NO_PROXY）；**跑真实矩阵前必须停生产 worker**（XAUTOCLAIM 抢任务）。
- 测试基建：`scripts/run_scenarios.py`（40 场景驱动，SCENARIO_IDS 过滤，clarify_answer/interrupt_first）、`scripts/gen_scenario_assets.py`（11 个真实资产）、`tests/realmodel/`（5 个真实 E2E）。

### 现存问题清单（新需求之外，仍欠着）
1. **0-LLM 命中率短板**：规则词表/成分映射覆盖率不足——「做一个 2x2 数字时钟，显示时和分」这类基础描述在本轮矩阵走了 llm-only；deterministic 编译内容成分缺失（widget 文本曾是"内容区"占位）；modify 长尾动词 3 族触云回退（"把…改成/换成/加上"只加了 guard 层 is_modify_intent，**未路由进 channel 的 resolve_target 重成包管线**）。
2. **S 矩阵残留**：S02/S05 模型澄清（期望生成，AWAITING question 文本采集缺失）；S16 已修复；S15 运行器前置链依赖；S39 五控件 plan 后歧义挂起；S27 口径问题（澄清回答后 COMPLETED=行为正确）。
3. **fan-in 部分失败语义**：2/3 成功时会话 COMPLETED+bundle_ref（部分失败只发 notice），是否应为 FAILED 待产品定夺。
4. **前端**：附件上传 UI 未实现；AWAITING question 文本未事件化（evidence_ref 承载，前端展示依赖不完整）。
5. **数据成分映射**：CSV 数据→表格内容、JSON 配置→主题、文本规格→样式，目前只到"洞察进 prompt"，没有"数据成分进 spec/模板"的确定性映射（这是 widget 内容占位的根因）。

---

## 二、用户新需求（2026-11-28 拍板，本 v2 的核心）

### N1. 把 v1 未实现项全部做完
`0 llm链路效果直达.md` 10 点中未达标项（详见该文档逐条对照，对话中达成度评估 ~70-75%）：生成中取消重生成（#7，~20%）、视频循环/次数限制播放、文本规格内容进 spec、前端上传 UI、question 事件化、「继续生成」意图词表、跨周期真实时钟场景 E2E。

### N2. 解释器处理**所有**附件类型；工具函数合集覆盖全部附件处理场景
- 现状缺口：**视频**的处理在解释器/确定性通道侧没有封装（当前只有模型经 L2 工具调用的路径，S08 走的是 llm-only）。
- 要求：5 类附件（图片/视频/CSV/JSON/文本）的处理函数**全部封装成解释器可确定性调用的工具**（经 capability_planner→capability_load_fn 管线），不够就继续封装；合集要基本覆盖所有附件处理场景（图片：底图/占位/区域裁剪/OCR/主色/缩放；视频：探测/截帧/区间截取/循环播放元数据/次数限制；CSV：解析/筛选/排序/聚合/选列/统计；JSON：解析/字段抽取/校验；文本：摘录/清洗/切片/编码检测/注入脱敏）。
- 封装位置：`packages/agent_core/tools/registry.py` + `services/orchestrator/capabilities.py`（handler），并同步 `services/guardrails/interpreter/capability_planner.py` 的用途→工具映射。

### N3. **所有附件处理结果都要能放进 widget**
- 现状：图片类已实证（embed_assets→image_data_url）；CSV/JSON/文本的"数据成分进 spec/模板"未打通。
- 要求：建立"派生件/数据 → layout_slots/data_contract → render_tsx 模板成分"的确定性映射（数据表格成分、配置主题成分、规格文本成分），消灭"内容区"占位。

### N4. 解释器先查会话内已生成 widget 定位修改目标
- 现状：机制在 channel，但 modify 词表长尾导致修改描述走 LLM。
- 要求：把 guard 层 `is_modify_intent`（intent_cascade.py）与解释器 `WIDGET_MODIFY` 判定统一扩充，让修改描述**路由进 channel 的 resolve_target→merge_rework_slots→rework 重成包管线**（0-LLM 修改）；定位歧义→target_choices 反问；找不到→反问。

### N5. **混合生成管线：0-LLM 先产 tsx，LLM 做主观修饰**（本次最重要的新想法）
用户描述举例与分级：
1. **一级（整体修饰）**：「使用这个附件作为 widget 的底图，并且把附件做得清新一些」——0-LLM 路由先产出基础 tsx（附件嵌入+结构），再把 tsx 交给 LLM 做主观修饰（清新/好看/高级感），修饰后**必须重过四门禁**再成包。
2. **二级（分段修饰）**：「把头部调整得更清新一些，把尾部调整得更好看些」——需要把 tsx 按 layout_slots 分段，分别交给 LLM 处理后重新拼装（分段布局），再整体过门禁。
3. **三级（修改场景主观美化）**：修改 widget 时要求"整体或某个部分做得更好看些"——先 resolve_target 定位目标 spec/tsx，再做一级/二级修饰流程。
4. **升级规则**：同一 widget 用户**修改超过一次**仍不满意（第 2 次之后的修改请求），**直接交 LLM 全量处理**，不再走 0-LLM 先产（避免反复模板修饰收敛不了）。
5. **实现要点**：主观语句（清新/好看/高级/可爱等审美词）由 0-LLM 路由识别为"需 LLM 修饰"标记（不试图自己满足）；0-LLM 产物作为 LLM 的**底稿**（不是丢弃）；LLM 修饰的输出仍是信封 tsx → 同一物化管线（三门禁不豁免）；分段修饰需要 render_tsx 的 layout_slots 分段边界信息传给 LLM。

### N6. 主观语句/超出描述与附件能力的场景 → 直接 LLM 降级
- 例：「平时用 xxx 的图片作为 widget」（无明确生成规格、依赖外部素材/用户习惯）→ 直接走 LLM 降级链路，不走 0-LLM 硬解析。
- 判定原则：描述里的诉求**无法从描述+附件确定性解析**（外部素材、个人习惯、纯审美、开放式要求）→ LLM 降级。

### N7. System 提示词风险规避强化
- 版权声明：用户提供的图片/素材用于 widget 的版权责任提示；生成内容不得复制受版权保护的第三方作品样式/文案。
- 尽可能多地加入规避隐形风险的 system 描述（隐私/合规/安全/越权/数据外发/设备权限/未成年人等），位于 `packages/agent_core/context/slots.py` 的 SYSTEM_CONTRACT_TEXT（注意保持静态常量+单测断言同步）。
- 涉及 LLM 修饰/降级两条路径的提示词都要带（`_REWORK_SYSTEM`、`services/orchestrator/rework/model_ports.py`、生成回路系统契约）。

---

## 三、建议的实施顺序（新会话参考）

1. N7 提示词风险强化 + N6 主观/外部素材降级判定词（最小改动先行）
2. N4 修改意图路由进 channel 重成包（词表统一+管线接通，实测 S13 类）
3. N5 混合生成管线（一级→二级→三级，逐级落 ADR：建议先落"ADR-024 0-LLM 底稿 + LLM 主观修饰"）
4. N2 视频处理函数封装 + N3 数据成分映射（消灭内容区占位）
5. N1 清尾（生成中取消重生成、视频循环、前端上传 UI、question 事件化）
6. 全程用 `scripts/run_scenarios.py` 扩场景回归（当前 40 场景基线 PASS 37），新场景按 N5/N6 加

## 四、验收基线（新会话照此验收）

- 40 场景矩阵不回归（PASS≥37）；新增场景：一级修饰（附件底图+清新）、二级分段修饰、修改场景美化、二次修改转 LLM、外部素材降级、版权提示词存在性检查——每类至少 2 个场景真跑。
- 修饰后产物必须过四门禁且控件墙可见；0-LLM 修改走 resolve_target 重成包；二次修改直走 LLM。
- 全部数字当日实测；禁止 fake；生产缺配置 fail-fast；重大设计先落 ADR。
