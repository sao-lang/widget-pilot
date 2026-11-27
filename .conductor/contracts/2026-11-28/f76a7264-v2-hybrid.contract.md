# Change: f76a7264-v2-hybrid / 2026-11-28 / draft

## Why
0-LLM 直出管线对主观审美诉求（清新/好看/高级感）无法满足也无法降级；修改长尾动词触云回退、附件数据成分进不了 spec（"内容区"占位）、无 grid 修改 0-LLM 不可达、二次修改无升级规则。用户拍板（docs/0 llm链路效果直达-v2.md N1–N7）：0-LLM 先产底稿、LLM 做主观修饰、重过四门禁；附件处理函数全封装；附件结果全进 widget。

## Delta
- 新增 `MODIFY_INTENT_PATTERNS` 单一事实源（constants.py），替换 `is_modify_intent`（intent_cascade.py:83-94 内联正则）与 `_LOCAL_INTENT_MODIFY`（rule.py:105 内联正则）两处独立词表
- 新增 `SlotFill.needs_polish` 字段与解释器主观/外部素材词表 → `SUBJECTIVE` fallback
- 新增 `PolishLLMPort` 协议 + Gateway 实现 + `WIDGETPILOT_POLISH_LLM` env 门控；channel compiled 分支产底稿后走修饰端口，修饰输出走既有信封+四门禁物化
- 新增 layout_slots `segment` 分段字段（head/body/tail）与多 slot 编译/渲染/分段区间映射；契约四同步重生成
- 新增 resolve_target 命中后版本数≥2 → llm_fallback 升级规则
- 新增 compile_spec 消费 rows/palette/text → data_contract.sources 扩 `attachment`、style.palette、表格成分渲染（编译期内联静态数据）；embed_assets 放开文本类派生
- 新增工具：tool.video.loop_meta / tool.video.play_limit（或等价封装）、tool.json.validate、tool.text.excerpt、tool.image.resize/placeholder；修 capability_planner 前缀表/kind_allowed/参数解析/execute_chain 降级护栏
- 替换 SYSTEM_CONTRACT_TEXT（slots.py）与 _REWORK_SYSTEM（model_ports.py）内容：增版权声明+隐私/合规/越权/数据外发/设备权限/未成年人条款
- 新增 validate_chain 挂起与子任务澄清挂起两处 ASK_USER 事件发射
- 修改 rule.py 放行门：modify 族不再强制 grid；WIDGET_ANCHOR_PATTERNS 补 时钟/闹钟/待办/任务/清单

## Invariants
- 修饰/返工产物必须过四门禁才成包，绝不豁免、绝不假绿；DONE 无真实产物转 FAILED 纪律不变（ADR-019 D4/D5）
- 0-LLM 默认路径零云端调用语义不变；env 门控关闭时新管线零行为变化
- 40 场景基线 PASS≥37 不回归；既有单测语义不破坏（ADR-022 教训：词表扩充必须带分句/结构约束）
- source_purity：无 fake 实现/内存桩进源码；缺配置 fail-fast（PolishLLMPort 无 key+未开 env → 不注入，走 0-LLM 原产物）
- 契约四同步：改 widget_spec.schema.json 后 zod/openapi/enums/ts 全部重生成，drift=[]

## Affected
- services/guardrails/constants.py、services/guardrails/intent_cascade.py、services/guardrails/interpreter/{rule.py,types.py,capability_planner.py}
- services/deterministic/{channel.py,compiler.py,rework.py}
- services/orchestrator/{capabilities.py,deterministic_runner.py,dispatcher.py,rework/model_ports.py}
- packages/agent_core/context/slots.py、packages/agent_core/tools/registry.py
- packages/contracts/widget_spec.schema.json + 生成的 zod/ts 契约
- services/control_plane/bundles/service.py（version_count 消费）
- 设计文档：docs/设计决策总集.md（ADR-024，已落）、docs/0 llm链路效果直达-v2.md（验收回填）
- 测试：tests/unit/test_v2_hybrid.py（新）、既有 v3/attachment/planner 系列

## Acceptance
- `pytest tests/unit/test_v2_hybrid.py -q` 全绿（先 RED 后 GREEN）
- `.venv/Scripts/python.exe -m pytest -q` 全量绿（基线 1149-1153 passed + 新增）
- `pnpm contracts:check` drift=[]
- `python organs/conductor-review/scripts/source_purity.py check --strict` rc=0
- ruff + pyright 全绿
- 真实 API 场景真跑（SILICONFLOW_API_KEY env 注入，停生产 worker）：一级修饰/二级分段/修改美化/二次转 LLM/外部素材降级/版权存在性 各≥2 场景出 bundle_ref；40 基线不回归
- 版权/风险条款断言单测：SYSTEM_CONTRACT_TEXT 与 _REWORK_SYSTEM 含版权与风险关键词

## Open
- 前端附件上传 UI：待用户拍板 UI 形态后独立迭代（后端端点已就绪）
- 生成中取消重生成（中断语义设计）：待拍板（涉及沙箱子进程清理/幂等）
- 跨周期真实时钟场景 E2E：测试基建专项，低优待排期
- fan-in 部分失败=COMPLETED+notice 语义：维持现状，产品改判再动
