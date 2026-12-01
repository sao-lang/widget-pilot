"""M20 ProviderAdapter 接口规范（设计 §4.1【契约约定】）。

purity-exempt-file: 本文件为接口契约声明（Protocol + dataclass）；"可被 fake
整体替换"是 M20 设计 §4.1 的原文契约语言（描述测试替身机制），非 fake 实现。

adapter 无状态、纯配置实例化、可被 fake 整体替换（不变量 I1）；构造只接收
ProviderConfig（model_providers.yaml 校验后对象），不读全局状态、不缓存跨请求
信息、不自行解析密钥以外的环境状态。

本模块与 M03 的关系：M03 ``provider.py`` 是 httpx 直连与 usage 归一内核（不改），
本 Protocol 是其上的每供应商实现规范；生产装配 = ProviderRegistry（resolve）+
当前激活 ProviderAdapter，测试替身 = fake provider 整体替换 adapter。
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from packages.agent_core.types import Delta, JsonObject, Message, ModelOutput, Usage

type WireApi = Literal["chat_completions", "responses"]
"""provider 级线协议（§6.2）；responses 为 v1.4 设计占位，本轮 fail-fast（见缺口文档）。"""

type ProviderHealthValue = Literal["HEALTHY", "DEGRADED", "UNAVAILABLE"]
"""健康三值（§3.3）：只上报 M11，判定与熔断归 M11。"""


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    """一次供应商调用请求（§4.1）。

    Attributes:
        messages: M07/M03 既有消息结构（多模态含 image_ref）。
        model_id: 能力矩阵中已登记的模型标识。
        params: {temperature, max_tokens, timeout_s}（来自 yaml models.*.params）。
        tier: 请求档位（契约字符串）。
        stream: 是否流式。
        trace_id: 贯穿日志与审计的追踪标识。
        tools: 原生 function calling 工具表（ADR-030，OpenAI tool 形状；
            None=不启用；adapter 原样透传 chat-completions 请求体）。
    """

    messages: list[Message]
    model_id: str
    params: dict[str, float | int]
    tier: str
    stream: bool
    trace_id: str = ""
    tools: list[JsonObject] | None = None


@dataclass(frozen=True, slots=True)
class ResolvedChoice:
    """resolve(tier) 的纯函数结论（I3：同 tier + 同配置版本必得同一结论）。

    Attributes:
        provider: provider 名（registry 键）。
        model_id: 能力矩阵中已登记的模型标识。
        params: 采样参数（temperature/max_tokens/timeout_s）。
        capability: 能力矩阵条目（vision/json_mode 等校验依据）。
    """

    provider: str
    model_id: str
    params: dict[str, float | int]
    capability: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """adapter 能力声明（与能力矩阵互校：不一致 → 启动警告，影子期阻断切换）。"""

    wire_api: str
    json_mode: str
    vision: bool
    prompt_caching: str


@runtime_checkable
class ProviderAdapter(Protocol):
    """供应商适配器五方法（§4.1）；无状态，可被 fake 整体替换。"""

    def complete(self, req: ProviderRequest) -> ModelOutput:
        """非流式 / 聚合完成；usage 必为归一结构（I5 三核心字段缺失即失败）。"""
        ...

    def stream(self, req: ProviderRequest) -> Iterator[Delta]:
        """流式完成（经 M03 stream.py 分帧 + wire 事件解码归一）；流中无副作用。"""
        ...

    def normalize_usage(self, raw: JsonObject | None) -> Usage:
        """供应商 usage 原始字段 → M03 统一 Usage（缺 prompt/completion/total 抛错）。"""
        ...

    def health_check(self) -> ProviderHealthValue:
        """轻量探测（GET {base_url}/models，短超时）；只返回状态不做熔断决策。"""
        ...

    def capabilities(self) -> ProviderCapabilities:
        """返回该 adapter 支持的能力声明，与能力矩阵登记互校。"""
        ...


__all__ = [
    "ProviderAdapter",
    "ProviderCapabilities",
    "ProviderHealthValue",
    "ProviderRequest",
    "ResolvedChoice",
    "WireApi",
]
