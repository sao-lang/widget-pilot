"""M03 模型直连与 usage 归一（§11.7 / §4.1 L1）。

用 httpx 直接请求 chat-completions 兼容端点；换模型只改配置。不同供应商
usage 字段归一到 Usage。RetryPolicy 只处理基础设施故障（429/5xx/网络），
指数退避有上限（§4.4/§4.5）；业务失败不重试。

类型改造后：provider 原始响应用 :data:`JsonObject` 承载（结构由供应商决定，
统一聚到一处），不再裸 ``dict[str, Any]``。

类型契约：``data``/``extra``/``tools`` 的 JSON 形态分别由 JsonObject、
list[JsonObject] 聚集；从 JsonValue 联合取值时，数值字段按供应商 schema 以
``cast(int | str | float, ...)`` 收窄，工具表以 ``cast(JsonValue, ...)`` 越过
list 不变性——两处 cast 只影响静态检查，运行时取值与请求体完全不变。
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import httpx

from packages.agent_core.errors import CoreError
from packages.agent_core.types import JsonObject, JsonValue, Message, ModelOutput, Usage
from packages.contracts.enums import ModelTier, ReasonCode


def normalize_usage(raw: JsonObject | None) -> Usage:
    """跨供应商 usage 归一：OpenAI(prompt/completion) 与 Anthropic(input/output)。

    供应商键名不固定，但值都是 JSON 数；从 JsonObject 中按优先级取整数。
    缓存命中 token 提取（2026-11-29 接线）：DeepSeek ``prompt_cache_hit_tokens`` /
    OpenAI ``prompt_tokens_details.cached_tokens`` / 通用 ``cached_tokens``；
    未上报时为 0（不编造）。
    """
    data: JsonObject = raw or {}
    inp = data.get("input_tokens", data.get("prompt_tokens", data.get("promptTokens", 0))) or 0
    out = data.get("output_tokens", data.get("completion_tokens", data.get("completionTokens", 0))) or 0
    return Usage(
        input_tokens=int(cast(int | str | float, inp)),
        output_tokens=int(cast(int | str | float, out)),
        cached_tokens=_cache_hit_tokens(data),
    )


def _cache_hit_tokens(data: JsonObject) -> int:
    """跨供应商缓存命中 token 提取；无任何已知字段时返回 0（诚实缺省）。

    优先级：DeepSeek 专属键 → 通用键 → OpenAI 嵌套 ``prompt_tokens_details``。
    """
    direct = (
        data.get("prompt_cache_hit_tokens")
        or data.get("cached_tokens")
        or data.get("cachedTokens")
        or 0
    )
    if direct:
        return int(cast(int | str | float, direct))
    details = data.get("prompt_tokens_details")
    if isinstance(details, dict):
        # usage.cached_tokens 由供应商 schema 约定为数值标量；cast 仅收窄静态类型，int() 调用不变
        return int(cast(int | str | float, details.get("cached_tokens", 0) or 0))
    return 0


def with_retry[T](
    fn: Callable[[], T],
    max_retries: int = 3,
    base_delay: float = 0.5,
    sleep: Callable[[float], None] | None = None,
) -> T:
    """基础设施故障指数退避（有上限）；业务失败立即上抛，不重试。"""
    sleeper = sleep or time.sleep
    last: CoreError | None = None
    # 总尝试次数 = 首次 + max_retries 次重试，超次数即退出，避免无限重试
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except CoreError as e:
            # 业务失败重试无意义，立即上抛交由调用方走 REPAIR/终态
            if e.retryable is False:
                raise  # 业务失败不重试
            last = e
            # 仅在还有重试余量时退避，末次失败不再空等直接退出
            if attempt < max_retries:
                sleeper(base_delay * (2 ** attempt))
        except Exception as e:  # noqa: BLE001 - 未知异常按基础设施故障处理（有上限）
            # 未知异常同样受重试上限约束，耗尽后统一抛出
            last = CoreError.infra(ReasonCode.MODEL_ERROR, str(e))
            # 末次不再退避：无后续尝试时休眠只是无谓等待
            if attempt < max_retries:
                sleeper(base_delay * (2 ** attempt))
    raise last or CoreError.infra(ReasonCode.MODEL_ERROR, "retry exhausted")


def _aggregate_sse(resp: httpx.Response) -> JsonObject:
    """把 SSE 分帧流聚合为与非流式同形的 JsonObject（choices[0].message.content）。

    规则：逐行解析 ``data: {...}`` 帧，跳过 ``[DONE]`` 与空行；拼接
    ``delta.content``（``reasoning_content`` 思考帧不进正文）；usage 取
    最后一帧携带的统计（stream_options 含 usage 时供应商随末帧下发）。
    """
    content_parts: list[str] = []
    usage: JsonObject | None = None
    model_name = ""
    for line in resp.text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            frame = json.loads(payload)
        except json.JSONDecodeError:
            continue  # 非法帧跳过（分帧解析容错，不整体失败）
        if isinstance(frame.get("model"), str):
            model_name = frame["model"]
        raw_usage = frame.get("usage")
        if isinstance(raw_usage, dict):
            usage = raw_usage
        choices = frame.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            delta = choices[0].get("delta")
            if isinstance(delta, dict):
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    content_parts.append(piece)
    return {
        "choices": [{"message": {"role": "assistant", "content": "".join(content_parts)}}],
        "usage": usage or {},
        "model": model_name,
    }


def complete(
    messages: list[Message],
    tier: str = "standard",
    stream: bool = True,
    *,
    endpoint: str = "",
    api_key: str = "",
    model: str = "",
    params: JsonObject | None = None,
    tools: list[JsonObject] | None = None,
) -> ModelOutput:
    """§11.3 调用形态：httpx 直连 chat-completions 兼容端点。

    生产由服务层注入 endpoint/model；本函数保留直连实现，单测用 FakeModel
    替代（§8.1），不发起真实 HTTP。

    M20 增补（2026-11-26）：``params``（temperature/max_tokens/timeout_s）由
    ProviderRegistry 从 model_providers.yaml 解析后透传，入复现指纹的采样参数
    得以下发；分帧与 usage 归一内核零改动。

    ADR-030（原生 function calling）：``tools`` 非 None 时进请求体
    （OpenAI tool 形状）；``message.tool_calls`` 仅在**非流式**分支解析
    （SSE delta.tool_calls 分帧聚合未实现，诚实限制——流式+tools 调用方
    自行回落文本信封）。
    """

    def call() -> JsonObject:
        """发起一次 HTTP 请求并把响应体解析为 JsonObject。"""
        import httpx
        body: JsonObject = {
            "model": model,
            "messages": [m.to_dict() for m in messages],
            "stream": stream,
        }
        extra = params or {}
        if "temperature" in extra:
            body["temperature"] = extra["temperature"]
        if "max_tokens" in extra:
            body["max_tokens"] = extra["max_tokens"]
        if tools is not None:
            # tools 元素均为 JsonObject（dict 子集，属 JsonValue）；cast 越过 list 不变性，运行赋同值
            body["tools"] = cast(JsonValue, tools)
        resp = httpx.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json=body,
            timeout=float(cast(float, extra.get("timeout_s", 60.0))),
        )
        if resp.status_code in (429, 500, 502, 503, 504):
            raise CoreError.infra(ReasonCode.MODEL_ERROR, f"HTTP {resp.status_code}: {resp.text[:200]}")
        resp.raise_for_status()
        if stream:
            # 2026-11-27 真实接入修复（硅基流动实测发现）：run 内核以 stream=True
            # 调用聚合消费网关，此前直接 resp.json() 解析 SSE 文本必然
            # "Expecting value: char 0"（SSE 首帧前缀 "data: " 非 JSON）。
            # 按适配器既定口径（"当前生产网关以聚合形态消费；SSE 分帧内核归
            # M03 stream.py"）聚合分帧为聚合形态返回。
            return _aggregate_sse(resp)
        # httpx.Response.json() 返回 Any；此处收口为 JsonObject 单一不确定结构
        return cast(JsonObject, resp.json())

    data = with_retry(call)
    content = ""
    tool_calls: tuple[JsonObject, ...] = ()
    choices = data.get("choices") or []
    # 只取第一个候选：chat-completions 兼容端点默认单候选，多候选由供应商配置
    if isinstance(choices, list) and choices:
        first = choices[0]
        # 供应商响应字段形态不固定，逐层判型后再取，避免非 dict 触发 AttributeError
        if isinstance(first, dict):
            message = first.get("message")
            # message 可能缺失或为其他类型，判型后才读取 content
            if isinstance(message, dict):
                raw_content: JsonValue = message.get("content", "")
                content = raw_content if isinstance(raw_content, str) else ""
                # ADR-030：原生 function calling 仅非流式解析（流式 delta 聚合未实现）
                if not stream:
                    raw_calls = message.get("tool_calls")
                    if isinstance(raw_calls, list):
                        tool_calls = tuple(
                            cast(JsonObject, c) for c in raw_calls if isinstance(c, dict)
                        )
    # 先取 usage 再判型：isinstance 收窄作用于局部变量，避免对 get() 二次调用失效
    raw_usage = data.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else None
    return ModelOutput(
        content=content,
        usage=normalize_usage(usage),
        tier=cast(ModelTier, tier),  # tier 由服务层配置为契约档位字符串
        raw=data,
        tool_calls=tool_calls,
    )
