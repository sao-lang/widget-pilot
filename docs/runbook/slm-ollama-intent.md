# Runbook · 本地 SLM（Ollama）意图解析层运维（ADR-032）

> **适用**：`services/guardrails/interpreter/local_slm.py`（第二层：本地小模型 + judge + 重试）。
> **形态**：Ollama 跑在 podman 容器（`wp-ollama`），CPU 推理；GPU 机器上 Ollama 自动探测并 offload，无需额外配置。

## 1. 启动 / 恢复

```bash
# 镜像（daocloud 白名单不含 ollama，用 1ms.run 或官方源）
podman pull docker.1ms.run/ollama/ollama:latest

# 容器（卷 wp-ollama 持久化模型权重）
podman run -d --name wp-ollama -p 127.0.0.1:11434:11434 \
  -v wp-ollama:/root/.ollama docker.1ms.run/ollama/ollama:latest

# 模型（0.6B–1.7B 拍板档；当前默认 qwen3:1.7b ≈ 1.36GB Q4）
podman exec -d wp-ollama ollama pull qwen3:1.7b

# 探活
curl http://127.0.0.1:11434/api/version
curl http://127.0.0.1:11434/api/tags   # 确认模型在列
```

## 2. 应用侧配置（env）

| 变量 | 默认 | 说明 |
|---|---|---|
| `WIDGETPILOT_OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Ollama 服务地址 |
| `WIDGETPILOT_SLM_MODEL` | `qwen3:1.7b` | 解析/judge 共用模型（0.6B–1.7B 档） |
| `WIDGETPILOT_SLM_BACKEND` | （空=启用） | 设 `off` 显式关闭本地层 → 诚实降级主 LLM 兜底 |

**降级语义**：服务不可达 / 模型未装 / `off` → 本地层不可用（`LOCAL_PARSE` span 落
`status=unavailable` + reason）→ 两路失败 → 主 LLM 最终兜底（`MAIN_LLM_FALLBACK`
span 带 failure_category）。**禁止假模型/内存桩顶替**。

## 3. 约束解码与确定性

- 解析/judge 均走 Ollama `/api/chat` 的 `format`（JSON Schema）= 语法级约束；
  `think: false` 关闭 Qwen3 思考直出 JSON（不带该参数会 320 token 全耗在 thinking）。
- `options.seed=42` 固定采样——**eval_parse hit@1 门禁依赖确定性**；更换模型/量化
  必须复跑 `python scripts/eval_parse.py --object pipeline`（≥0.95 硬门槛）。
- 多轮 messages（system + few-shot 13 例 + 当前描述）走模型原生 chat 模板；
  单条 prompt 塞 few-shot 经实测被约束解码稀释（意图族判不准）。
- 路由器三维信号中 `instance_count`/`target` 类理由注入 system 提示（确定性引导
  小模型用对 `*_MULTI` 族）；`grid missing` 类槽位理由**不进**提示（实测诱导误判取消）。

## 4. judge 与重试

- judge = 同一 SLM 第二次受约束调用（rubric：intent_ok / slot_coverage /
  target_resolvable / ambiguity，均分 0–1）。`target_resolvable` 对无目标意图
  （GENERATE/SESSION_QUERY/OUT_OF_SCOPE/CLARIFY）恒 1.0。
- `score ≥ 0.80` 接受；`[0.50, 0.80)` 降温度（0.3→0.1）+ 简化 schema 重试 1 次
  （RETRY span 落前后分数）；`< 0.50` 或 judge 不可用 → 主 LLM 兜底。

## 5. 观测

- trace：`LOCAL_PARSE`（intent/instances/耗时/不可用终态）、`LOCAL_JUDGE`（四维分 +
  聚合分 + 是否通过）、`RETRY`（attempt/前后分数）——与 DISPATCH 同域同树。
- 本地推理不计云端 token；耗时进 span（`backend_latency_ms`）。
- 分层指标：`python scripts/eval_parse.py --object pipeline`（hit@1/路由准确率/
  judge 接受率/重试率/兜底率/分路径延迟）。

## 6. 已知边界（2026-12-01 实测）

- 混排主意图（取消+生成、控件+设备操作）1.7B 判定方差：金样本 2/60 在此（P11/P51）。
- CPU 推理 local 路径延迟中位 ~6-13s/次（4GB 显存机器未实测 GPU offload）。
- 更大模型（qwen3:4b+）超出 ADR-032 拍板档位，不启用。
