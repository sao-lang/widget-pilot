"""本地 SLM 解析层（ADR-032 决策4 / 开放项拍板1）：SLM 一次产完整 IntentIR。

形态拍板（2026-12-01 开放项拍板，用户授权采用）：
- **SLM（0.6B–1.7B）+ 约束解码**，一次调用输出完整 IntentIR（意图 + 全部槽位 +
  instances[] + target_ref + missing_slots），不再拆"规则判意图 + 模型抽槽位"两步；
- 不扩 GLiNER 标签（7 标签实测注意力稀释 0.59→0，与"一次产全量"目标冲突）；
- **judge = 同一 SLM 的第二次受约束 rubric 调用**（intent 正确性 / 槽位覆盖 /
  target 可解析 / 歧义度，均分聚合 0–1），禁止用模型自报 confidence 当分数；
- 阈值：score ≥ 0.80 接受；0.50 ≤ score < 0.80 降温度+简化 schema **重试 1 次**；
  score < 0.50 或模型/服务不可用 → 主 LLM 最终兜底；
- **资源门控诚实降级**：模型或服务不可用 = 本地层不可用，直接降主 LLM；
  禁止假模型/内存桩顶替。

推理运行形态（用户拍板 2026-12-01）：**Ollama（podman 容器 wp-ollama，CPU）**
+ JSON Schema 结构化输出（``format`` 参数 = 约束解码；``think: false`` 关闭
Qwen3 思考直出 JSON）。默认模型 ``qwen3:1.7b``（0.6B–1.7B 档）；GPU 可用时
容器侧自行 offload（Ollama 自动探测），门控语义 = 「模型/服务不可用即层不可用
降主 LLM」。env：``WIDGETPILOT_OLLAMA_BASE_URL``（默认 127.0.0.1:11434）、
``WIDGETPILOT_SLM_MODEL``（默认 qwen3:1.7b）、``WIDGETPILOT_SLM_BACKEND=off``
可显式关闭本地层（诚实降级，不造假）。

llama.cpp 直连形态（GGUF + GBNF）经实测放弃：Windows py3.13 无预编译 wheel、
源码构建无 MSVC 工具链——容器化 Ollama 形态同为本地推理，资源门控语义一致。
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Protocol, cast
from urllib import error as urlerror
from urllib import request as urlrequest

from packages.agent_core.types import JsonObject, JsonValue

logger = logging.getLogger(__name__)

ACCEPT_THRESHOLD = 0.80
"""judge 聚合分接受阈值（ADR-032 拍板）。"""

RETRY_THRESHOLD = 0.50
"""低于本分不重试（直接降主 LLM）；[0.50, 0.80) 重试 1 次。"""

MAX_RETRIES = 1

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_SLM_MODEL = "qwen3:1.7b"
DEFAULT_TIMEOUT_S = 180
SLM_SEED = 42
"""采样种子（可复现；评测门禁确定性要求）。"""

_FAMILIES = (
    "GENERATE_SINGLE", "GENERATE_MULTI", "MODIFY_SINGLE", "MODIFY_MULTI",
    "CONTINUE_SINGLE", "CONTINUE_MULTI", "CANCEL_TASK", "SESSION_QUERY",
    "OUT_OF_SCOPE", "CLARIFY",
)

# ── 约束解码 JSON Schema（Ollama format 参数 = 语法级约束）──────────────────

PARSE_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(_FAMILIES)},
        "instances": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "target_ref": {"type": "object"},
                    "slots": {"type": "object"},
                    "missing_slots": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["slots"],
            },
        },
        "slots": {"type": "object"},
        "missing_slots": {"type": "array", "items": {"type": "string"}},
        "target_ref": {"type": "object"},
        "attachment_refs": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["intent", "instances", "slots", "missing_slots"],
}

JUDGE_SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        key: {"type": "number", "minimum": 0, "maximum": 1}
        for key in ("intent_ok", "slot_coverage", "target_resolvable", "ambiguity")
    },
    "required": ["intent_ok", "slot_coverage", "target_resolvable", "ambiguity"],
}

# ── Prompt（think=false 由请求参数承担，不依赖软开关）───────────────────────

_PARSE_SYSTEM = (
    "你是手机控件(widget)意图解析器。只输出一个 JSON 对象，不要输出任何其他文字。\n"
    "字段：intent（意图族）、instances（数组，每项 {slots, missing_slots}）、slots"
    "（会话级槽位）、missing_slots（数组），可选 target_ref、attachment_refs。\n"
    f"intent 只能取：{'、'.join(_FAMILIES)}。\n"
    "规则：\n"
    "1. 解析不出的槽位写进 missing_slots（缺 grid 写 \"grid\"），绝不编造取值；\n"
    "2. 修改/继续/取消的目标含糊（\"那个/刚才的/旧的\"且无序数或任务号）→ 不写 "
    "target_ref，并在 missing_slots 加 \"target\"；\n"
    "3. 教程咨询（怎么添加/如何设置/怎么用）→ intent=OUT_OF_SCOPE；\n"
    "4. 与控件生成无关的请求 → intent=OUT_OF_SCOPE；\n"
    "5. 混排多个诉求且无法判断主诉求 → intent=CLARIFY；\n"
    "6. 生成多个控件（数量词>1 或多个宿主位置）→ GENERATE_MULTI 且 instances 逐项给出；\n"
    "7. 修改/继续多个目标（都/全部/分别）→ MODIFY_MULTI/CONTINUE_MULTI；\n"
    "8. slots 里常用键：grid（如 2x2）、host（桌面/主屏/锁屏/负一屏）、content（内容）；\n"
    "9. 只有「查这个会话里生成过哪些控件/任务」才是 SESSION_QUERY；问现实世界信息"
    "（天气/股价/新闻等）或闲聊咨询 → OUT_OF_SCOPE。"
)

_PARSE_FEWSHOT: tuple[tuple[str, str], ...] = (
    (
        "做一个2x2时钟",
        ('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"grid":"2x2","content":"时钟"},'
        '"missing_slots":[]}],"slots":{"grid":"2x2","content":"时钟"},"missing_slots":[]}'),
    ),
    (
        "把日历控件改成4x4的",
        ('{"intent":"MODIFY_SINGLE","instances":[{"slots":{"grid":"4x4"},'
        '"missing_slots":[]}],"slots":{"grid":"4x4"},"missing_slots":[],'
        '"target_ref":{"target":"日历控件"}}'),
    ),
    (
        "继续做刚才那个任务",
        ('{"intent":"CONTINUE_SINGLE","instances":[{"slots":{},"missing_slots":["target"]}],'
        '"slots":{},"missing_slots":["target"]}'),
    ),
    (
        "卡片怎么添加到桌面",
        ('{"intent":"OUT_OF_SCOPE","instances":[{"slots":{},"missing_slots":[]}],'
        '"slots":{},"missing_slots":[]}'),
    ),
    (
        "桌面放个2x2天气卡片，锁屏再放个4x4日期卡片",
        ('{"intent":"GENERATE_MULTI","instances":[{"slots":{"grid":"2x2","content":"天气",'
        '"host":"桌面"},"missing_slots":[]},{"slots":{"grid":"4x4","content":"日期",'
        '"host":"锁屏"},"missing_slots":[]}],"slots":{"grid":"2x2"},"missing_slots":[]}'),
    ),
    (
        "算了取消吧",
        ('{"intent":"CANCEL_TASK","instances":[{"slots":{},"missing_slots":["target"]}],'
        '"slots":{},"missing_slots":["target"]}'),
    ),
    (
        "今天天气怎么样",
        ('{"intent":"OUT_OF_SCOPE","instances":[{"slots":{},"missing_slots":[]}],'
        '"slots":{},"missing_slots":[]}'),
    ),
    (
        "查一下本会话生成了哪些widget",
        ('{"intent":"SESSION_QUERY","instances":[{"slots":{},"missing_slots":[]}],'
        '"slots":{},"missing_slots":[]}'),
    ),
    (
        "把两个日历都改成 4x4",
        ('{"intent":"MODIFY_MULTI","instances":[{"slots":{"grid":"4x4"},"missing_slots":[]},'
        '{"slots":{"grid":"4x4"},"missing_slots":[]}],"slots":{"grid":"4x4"},'
        '"missing_slots":[],"target_ref":{"target":"两个日历"}}'),
    ),
    (
        "算了取消吧",
        ('{"intent":"CANCEL_TASK","instances":[{"slots":{},"missing_slots":["target"]}],'
        '"slots":{},"missing_slots":["target"]}'),
    ),
    (
        "把桌面上那三个待办清单分别加上优先级显示",
        ('{"intent":"MODIFY_MULTI","instances":[{"slots":{"content":"优先级"},'
        '"missing_slots":[]},{"slots":{"content":"优先级"},"missing_slots":[]},'
        '{"slots":{"content":"优先级"},"missing_slots":[]}],"slots":{"content":"优先级"},'
        '"missing_slots":[],"target_ref":{"target":"三个待办清单"}}'),
    ),
    (
        "继续做刚才那两个没完成的任务",
        ('{"intent":"CONTINUE_MULTI","instances":[{"slots":{},"missing_slots":["target"]},'
        '{"slots":{},"missing_slots":["target"]}],"slots":{},'
        '"missing_slots":["target"]}'),
    ),
    (
        "做个卡片，顺便帮我订明天早上八点的闹钟",
        ('{"intent":"CLARIFY","instances":[{"slots":{},"missing_slots":["intent"]}],'
        '"slots":{},"missing_slots":["intent"]}'),
    ),
    (
        "随便做个好看的东西",
        ('{"intent":"CLARIFY","instances":[{"slots":{},"missing_slots":["intent"]}],'
        '"slots":{},"missing_slots":["intent"]}'),
    ),
    (
        "调整一下桌面布局",
        ('{"intent":"CLARIFY","instances":[{"slots":{},"missing_slots":["intent"]}],'
        '"slots":{},"missing_slots":["intent"]}'),
    ),
    (
        "先取消旧的，再做个 3x3 天气卡片",
        ('{"intent":"GENERATE_SINGLE","instances":[{"slots":{"grid":"3x3","content":"天气"},'
        '"missing_slots":[]}],"slots":{"grid":"3x3"},"missing_slots":[]}'),
    ),
    (
        "做个卡片之余把旧的取消掉",
        ('{"intent":"GENERATE_SINGLE","instances":[{"slots":{},"missing_slots":["grid"]}],'
        '"slots":{},"missing_slots":["grid"]}'),
    ),
)

_RETRY_SYSTEM = (
    "你是控件意图解析器。上一次解析未通过质检。只输出 JSON："
    '{"intent":"<意图族>","instances":[{"slots":{...},"missing_slots":[...]},...]，'
    '"slots":{...},"missing_slots":[...]}。'
    "意图族只取：" + "、".join(_FAMILIES) + "。解析不出的槽位写进 missing_slots，绝不编造。"
)

_JUDGE_SYSTEM = (
    "你是意图解析质检员(judge)。给定用户描述和解析结果，输出四个 0-1 分数：\n"
    "intent_ok：意图族判定是否正确；slot_coverage：槽位覆盖完整且无编造；\n"
    "target_resolvable：目标引用是否明确可解析（仅 MODIFY/CONTINUE/CANCEL 需要 "
    "target_ref；GENERATE/SESSION_QUERY/OUT_OF_SCOPE/CLARIFY 无目标概念，恒打 1.0）；"
    "ambiguity：歧义程度（0=无歧义 1=严重歧义）。\n"
    "意图族定义（intent_ok 以此为准）：\n"
    "- GENERATE_SINGLE/MULTI：生成一个/多个手机控件（有 grid 或宿主）；\n"
    "- MODIFY_SINGLE/MULTI：修改已有控件；CONTINUE_SINGLE/MULTI：继续未完成任务；\n"
    "- CANCEL_TASK：取消任务；SESSION_QUERY：查询本会话已生成的控件/任务；\n"
    "- OUT_OF_SCOPE：与控件生成无关的请求——问现实世界信息（天气/股票/新闻）、"
    "现实世界操作（买/卖/下单）、教程咨询（怎么添加）都属此类，判 OUT_OF_SCOPE 是正确的；\n"
    "- CLARIFY：混排多个诉求无法判断主诉求。\n"
    "缺槽不影响 intent_ok：GENERATE_SINGLE 缺 grid（missing_slots=[grid]）意图仍正确 → intent_ok=1.0。\n"
    "评分示例：描述「今天天气怎么样」解析为 OUT_OF_SCOPE → intent_ok=1.0；"
    "「做个卡片顺便订闹钟」混排设备操作 → CLARIFY 才正确，GENERATE_SINGLE 则 intent_ok=0；"
    "「随便做个好看的东西」「调整一下桌面布局」无具体控件/目标信息 → CLARIFY 才正确，OUT_OF_SCOPE/MODIFY_SINGLE 则 intent_ok=0；"
    "「做个卡片之余把旧的取消掉」混排取消+生成 → 主意图是生成，GENERATE_SINGLE 才正确，CLARIFY/CONTINUE 则 intent_ok=0；"
    "「把桌面上所有的卡片都改成…」「三个清单分别加上…」多目标修改 → MODIFY_MULTI 才正确，CLARIFY/CONTINUE 则 intent_ok=0；"
    "「继续做那两个任务」多目标继续 → CONTINUE_MULTI 才正确，CONTINUE_SINGLE 则 intent_ok=0。"
)


def ollama_base_url() -> str:
    """Ollama 服务地址（env 覆盖；podman 容器映射 127.0.0.1:11434）。"""
    return os.environ.get("WIDGETPILOT_OLLAMA_BASE_URL", DEFAULT_OLLAMA_BASE_URL)


def slm_model_name() -> str:
    """SLM 模型名（env 覆盖；0.6B–1.7B 档）。"""
    return os.environ.get("WIDGETPILOT_SLM_MODEL", DEFAULT_SLM_MODEL)


class SlmBackend(Protocol):
    """SLM 后端窄端口（生产 = Ollama；测试 = tests/support 显式替身）。"""

    def complete(self, messages: list[JsonObject], grammar: str, *, max_tokens: int,
                 temperature: float) -> str | None:
        """受约束补全；后端不可用/推理失败返回 None（不造假）。

        ``messages`` = 多轮 ChatML（system + few-shot 对 + 当前用户描述）；
        ``grammar`` 参数在 Ollama 形态下是 JSON Schema（结构化输出约束）。
        """
        ...

    @property
    def available(self) -> bool: ...

    @property
    def unavailable_reason(self) -> str: ...

    def last_latency_ms(self) -> int: ...


class OllamaBackend:
    """Ollama HTTP 后端（podman 容器 wp-ollama；JSON Schema 结构化输出）。

    可用性 = ``WIDGETPILOT_SLM_BACKEND != off`` 且 /api/tags 含目标模型；
    模型/服务不可用 = 本地层不可用（诚实降级主 LLM，不造假）。
    """

    def __init__(self, *, base_url: str | None = None, model: str | None = None,
                 timeout_s: int = DEFAULT_TIMEOUT_S) -> None:
        self._base = (base_url or ollama_base_url()).rstrip("/")
        self._model = model or slm_model_name()
        self._timeout_s = timeout_s
        self._unavailable_reason = ""
        self._latency_ms = 0
        self._disabled = os.environ.get("WIDGETPILOT_SLM_BACKEND", "").lower() == "off"

    @property
    def available(self) -> bool:
        if self._disabled:
            self._unavailable_reason = "LAYER_UNAVAILABLE: WIDGETPILOT_SLM_BACKEND=off"
            return False
        try:
            data = self._get_json(f"{self._base}/api/tags", timeout_s=5)
        except Exception as exc:  # noqa: BLE001 - 服务不可达是判定结果非异常
            self._unavailable_reason = f"LAYER_UNAVAILABLE: Ollama 不可达 {exc}"
            return False
        models_raw = data.get("models")
        names = {
            str(m.get("name", ""))
            for m in (models_raw if isinstance(models_raw, list) else [])
            if isinstance(m, dict)
        }
        if self._model not in names and self._model.split(":")[0] not in names:
            self._unavailable_reason = (
                f"LAYER_UNAVAILABLE: 模型缺失 {self._model}（已装: {sorted(names)}）"
            )
            return False
        return True

    @property
    def unavailable_reason(self) -> str:
        return self._unavailable_reason or "LAYER_UNAVAILABLE"

    def last_latency_ms(self) -> int:
        return self._latency_ms

    def _get_json(self, url: str, *, timeout_s: int) -> JsonObject:
        req = urlrequest.Request(url)
        with urlrequest.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def complete(self, messages: list[JsonObject], grammar: str, *, max_tokens: int,
                 temperature: float) -> str | None:
        """受约束补全（Ollama /api/chat；format=JSON Schema，think=false）。

        多轮 messages（system + few-shot 对 + 当前描述）走模型原生 chat 模板——
        单条 prompt 塞 few-shot 经实测被约束解码稀释（意图族判不准）。
        """
        schema = json.loads(grammar)
        body = {
            "model": self._model,
            "messages": messages,
            "format": schema,
            "stream": False,
            "think": False,
            # 固定 seed：评测与线上行为可复现（方差是 hit@1 门禁的天敌）
            "options": {"temperature": temperature, "num_predict": max_tokens,
                        "seed": SLM_SEED},
        }
        start = time.monotonic()
        try:
            req = urlrequest.Request(
                f"{self._base}/api/chat",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlrequest.urlopen(req, timeout=self._timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urlerror.URLError, TimeoutError, ValueError) as exc:
            self._latency_ms = int((time.monotonic() - start) * 1000)
            logger.warning("SLM Ollama 推理失败：%s", exc)
            return None
        self._latency_ms = int((time.monotonic() - start) * 1000)
        message = data.get("message") or {}
        return str(message.get("content") or "") or None


class LocalSlmInterpreter:
    """本地 SLM 解析 + judge + 一次重试（ADR-032 决策4 编排；span 由路由层发射）。"""

    def __init__(self, backend: SlmBackend | None = None) -> None:
        self._backend = backend if backend is not None else OllamaBackend()

    @property
    def backend(self) -> SlmBackend:
        return self._backend

    def parse(self, description: str, *, simplified: bool = False,
              hints: list[str] | None = None) -> JsonObject | None:
        """受约束解析 → 契约 dict（layer/retries/evidence 由路由层补）；失败 None。

        ``hints``：路由器三维信号（可观测理由复用为解析提示）——确定性引导
        小模型用对 *_MULTI 族（1.7B 对多目标词敏感度不足，实测必要）。
        """
        hint_text = ""
        if hints:
            hint_text = (
                "\n补充信号（路由器三维判定，据此校准意图族——"
                "instance_count 信号指向 *_MULTI 族；target 信号指向目标不明确，"
                "泛泛描述无具体控件时用 CLARIFY）：\n- " + "\n- ".join(hints)
            )
        if simplified:
            # 重试：简化 schema 提示（不重放 few-shot，压输出长度）
            messages = [{"role": "system", "content": _RETRY_SYSTEM + hint_text},
                        {"role": "user", "content": description}]
        else:
            messages: list[JsonObject] = [
                {"role": "system", "content": _PARSE_SYSTEM + hint_text},
            ]
            for user, answer in _PARSE_FEWSHOT:
                messages.append({"role": "user", "content": user})
                messages.append({"role": "assistant", "content": answer})
            messages.append({"role": "user", "content": description})
        raw = self._backend.complete(
            messages, json.dumps(PARSE_SCHEMA, ensure_ascii=False),
            max_tokens=320,
            temperature=0.1 if simplified else 0.2,
        )
        if raw is None:
            return None
        return self._validate_parse(raw)

    def judge(self, description: str, parse_json: str) -> tuple[float, JsonObject] | None:
        """受约束 rubric 二次调用 → (聚合分 0-1, 四维明细)；失败 None。"""
        messages: list[JsonObject] = [
            {"role": "system", "content": _JUDGE_SYSTEM},
            {"role": "user", "content": f"用户描述：{description}\n解析结果：{parse_json}"},
        ]
        raw = self._backend.complete(
            messages, json.dumps(JUDGE_SCHEMA), max_tokens=64, temperature=0.1,
        )
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        dims: dict[str, float] = {}
        for key in ("intent_ok", "slot_coverage", "target_resolvable", "ambiguity"):
            value = data.get(key)
            if not isinstance(value, (int, float)) or not 0 <= float(value) <= 1:
                return None
            dims[key] = float(value)
        score = (
            dims["intent_ok"] + dims["slot_coverage"]
            + dims["target_resolvable"] + (1.0 - dims["ambiguity"])
        ) / 4.0
        return score, dict(dims)

    def _validate_parse(self, raw: str) -> JsonObject | None:
        """解析输出校验（结构化输出下仍守门）：intent 封闭族 + 结构形状。"""
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict) or str(data.get("intent", "")) not in _FAMILIES:
            return None
        instances = data.get("instances")
        if not isinstance(instances, list):
            return None
        clean_instances: list[JsonObject] = []
        for item in instances:
            if not isinstance(item, dict):
                continue
            slots = item.get("slots")
            if not isinstance(slots, dict):
                slots = {}
            missing = item.get("missing_slots")
            entry: JsonObject = {"slots": slots}
            if isinstance(missing, list):
                entry["missing_slots"] = [str(m) for m in missing if m]
            target_ref = item.get("target_ref")
            if isinstance(target_ref, dict) and target_ref:
                entry["target_ref"] = target_ref
            clean_instances.append(entry)
        if not clean_instances:
            clean_instances = [{"slots": {}}]
        slots_raw = data.get("slots")
        missing = data.get("missing_slots")
        out = cast(JsonObject, {
            "intent": str(data["intent"]),
            "instances": clean_instances,
            "slots": cast("dict[str, JsonValue]", dict(slots_raw))
            if isinstance(slots_raw, dict) else {},
        })
        if isinstance(missing, list):
            out["missing_slots"] = [str(m) for m in missing if m]
        target_ref = data.get("target_ref")
        if isinstance(target_ref, dict) and target_ref:
            out["target_ref"] = target_ref
        att_refs = data.get("attachment_refs")
        if isinstance(att_refs, list):
            out["attachment_refs"] = [str(a) for a in att_refs if a]
        return out


__all__ = [
    "ACCEPT_THRESHOLD", "MAX_RETRIES", "RETRY_THRESHOLD",
    "LocalSlmInterpreter", "OllamaBackend", "SlmBackend",
    "ollama_base_url", "slm_model_name",
]
