"""M20 OpenAI-compatible 通用 adapter（设计 §2.4：M03 provider.py 之上的参数化封装）。

purity-exempt-file: 类名 OpenAICompatAdapter / 文件名 adapter_openai_compat.py 是
M20 设计 §2.4 的权威命名（OpenAI-compatible 通称，非 legacy 兼容层语义）。

复用 M03 的 httpx 直连、usage 归一与 RetryPolicy 内核（分帧/归一零改动）；
本 adapter 只做「ResolvedChoice → M03 complete 入参」的参数化映射。
Responses wire adapter（adapter_responses.py）为 v1.4 设计占位未实现，
选 `wire_api: responses` 的配置在 registry 校验阶段即 fail-fast。
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

from packages.agent_core.model import provider as model_provider
from packages.agent_core.model.providers.protocol import (
    ProviderCapabilities,
    ProviderHealthValue,
    ProviderRequest,
)
from packages.agent_core.types import Delta, JsonObject, ModelOutput, Usage

if TYPE_CHECKING:
    from packages.agent_core.model.providers.config import ProviderConfig

_CHAT_COMPLETIONS_PATH = "/chat/completions"
_PROBE_TIMEOUT_S = 5.0


class OpenAICompatAdapter:
    """chat-completions wire adapter：无状态，纯配置实例化（I1）。"""

    def __init__(self, config: ProviderConfig) -> None:
        """注入该 provider 的已校验配置。

        Args:
            config: model_providers.yaml 校验后的 provider 条目。
        """
        self._config = config

    def _endpoint(self) -> str:
        """拼接 chat-completions 端点（§4.7：POST {base_url}/chat/completions）。"""
        return self._config.base_url.rstrip("/") + _CHAT_COMPLETIONS_PATH

    def _api_key(self) -> str:
        """进程内解析密钥（env 引用；不落日志/配置）。"""
        from packages.agent_core.model.providers.config import resolve_api_key

        return resolve_api_key(self._config.api_key_ref)

    def complete(self, req: ProviderRequest) -> ModelOutput:
        """非流式 / 聚合完成；usage 归一由 M03 内核承担（I5）。"""
        return model_provider.complete(
            list(req.messages),
            tier=req.tier,
            stream=req.stream,
            endpoint=self._endpoint(),
            api_key=self._api_key(),
            model=req.model_id,
            params=dict(req.params),
            tools=req.tools,
        )

    def stream(self, req: ProviderRequest) -> Iterator[Delta]:
        """流式完成（当前生产网关以聚合形态消费；SSE 分帧内核归 M03 stream.py）。"""
        out = self.complete(req)
        yield Delta(text=out.content)

    def normalize_usage(self, raw: JsonObject | None) -> Usage:
        """供应商 usage 原始字段 → M03 统一 Usage（I5）。"""
        return model_provider.normalize_usage(raw)

    def health_check(self) -> ProviderHealthValue:
        """轻量探测：GET {base_url}/models，短超时；只上报不做熔断决策（决策归 M11）。"""
        import httpx

        try:
            resp = httpx.get(
                self._config.base_url.rstrip("/") + "/models",
                headers={"Authorization": f"Bearer {self._api_key()}"},
                timeout=_PROBE_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - 探测失败即 UNAVAILABLE（只上报，不上抛）
            return "UNAVAILABLE"
        if resp.status_code < 500:
            return "HEALTHY" if resp.status_code < 400 else "DEGRADED"
        return "UNAVAILABLE"

    def capabilities(self) -> ProviderCapabilities:
        """返回该 adapter 的 wire 级能力声明（与能力矩阵互校）。

        json_mode=prompt_only：本 adapter 从不发送 response_format，JSON 输出走
        prompt-first + 校验回边（M03 §11.5 语义）；vision=True 指 transport 支持
        多模态 content parts，单模型是否支持视觉以能力矩阵为准（resolve 门禁）；
        prompt_caching 随 provider 配置声明（2026-11-29 接线：不再是硬编码 none），
        per-model 门禁仍以 capability_matrix 为准。
        """
        return ProviderCapabilities(
            wire_api=self._config.wire_api,
            json_mode="prompt_only",
            vision=True,
            prompt_caching=self._config.prompt_caching,
        )


__all__ = ["OpenAICompatAdapter"]
