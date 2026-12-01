"""M20 ProviderRegistry：分档解析 + fallback 链执行（设计 §3.1 / §3.2 流程 A/C）。

`ProviderRegistryGateway` 实现 M03 ``ModelGateway`` Protocol（complete 签名逐字
对齐），内部：resolve(tier) 纯函数（I3）→ 能力矩阵防御性再校验（vision 门禁）→
按档内 fallback_chain 顺序尝试（每项经 M03 RetryPolicy 有界重试）→ 基础设施
故障换下一供应商并发 notice（降级提示），链耗尽抛 ``MODEL_ERROR``（I7 有界）。
全程不触碰业务 ``repair_count``（I6：与 M07 自纠正回边严格分离）。

配置热加载：``reload()`` 原子替换生效版本；失败冻结在最后已知版本并告警，
绝不半加载（§5.5）。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

from packages.agent_core.errors import CoreError
from packages.agent_core.model.providers.adapter_openai_compat import (
    OpenAICompatAdapter,
)
from packages.agent_core.model.providers.config import (
    ModelEntry,
    ModelProvidersConfig,
    load_config,
)
from packages.agent_core.model.providers.protocol import (
    ProviderRequest,
    ResolvedChoice,
)
from packages.agent_core.types import JsonObject, Message, ModelOutput
from packages.contracts.enums import ReasonCode

logger = logging.getLogger(__name__)

type NoticeSink = Callable[[str, str, str, str], None]
"""降级通知回调 (message, code, from_provider, to_provider)；生产由装配层绑定
M04 notice 事件通道，测试注入记录器。None 时不发通知（仅日志）。"""


def _primary_provider_names(config: ModelProvidersConfig) -> frozenset[str]:
    """各档链首模型归属的 provider 集合（ADR-030 密钥策略的"主链路"口径）。

    链首 provider key 缺失 = 主链路不完整 = 拒绝启动；链中备选缺失仅收窄
    降级面（告警禁用）。纯函数，供启动与热加载共用。
    """
    owner_of: dict[str, str] = {}
    for pname, provider in config.providers.items():
        for mid in provider.models:
            owner_of.setdefault(mid, pname)
    primary: set[str] = set()
    for chain in config.fallback_chain.values():
        if chain and chain[0] in owner_of:
            primary.add(owner_of[chain[0]])
    return frozenset(primary)


class ProviderRegistryGateway:
    """分档模型网关：resolve + adapter 装配 + fallback 链（ModelGateway Protocol 实现）。

    无状态可并发（配置只读）；同 tier + 同配置版本必得同一 model_id（I3）。
    """

    def __init__(
        self,
        config: ModelProvidersConfig,
        *,
        notice_sink: NoticeSink | None = None,
    ) -> None:
        """注入已校验配置与可选降级通知回调；启动期预解析全部密钥引用（复审 M2）。

        Args:
            config: ``model_providers.yaml`` 校验后对象。
            notice_sink: 降级提示回调（生产绑定 notice 事件通道）；None 只记日志。

        Raises:
            CoreError: 链首供应商（主链路）的 ``api_key_ref`` 解析失败（env 缺失
                等）——与「缺配置 fail-fast」一致，不带病启动到首个用户请求才报错。
        """
        self._disabled_providers = self._preresolve_keys(config)
        self._config = config
        self._notice_sink = notice_sink
        self._adapters: dict[str, OpenAICompatAdapter] = {
            name: OpenAICompatAdapter(provider)
            for name, provider in config.providers.items()
            if name not in self._disabled_providers
        }

    def _preresolve_keys(self, config: ModelProvidersConfig) -> set[str]:
        """启动/热加载前逐 provider 预解析密钥（ADR-030 策略）。

        链首供应商（任一档 fallback_chain[0] 归属）key 缺失 → 抛错拒绝启动
        （复审 M2 fail-fast 保留）；链中备选 key 缺失 → 告警 + 该 provider
        整体禁用（降级面收窄留证，不静默、不拒启）。

        Returns:
            被禁用的 provider 名集合（进入者从运行链剔除）。
        """
        from packages.agent_core.model.providers.config import resolve_api_key

        disabled: set[str] = set()
        primary = _primary_provider_names(config)
        for pname, provider in config.providers.items():
            try:
                resolve_api_key(provider.api_key_ref)
            except CoreError as exc:
                if pname in primary:
                    raise
                logger.warning(
                    "provider %s disabled: api key unavailable (%s); "
                    "fallback chains narrowed (ADR-030)",
                    pname, exc,
                )
                disabled.add(pname)
        return disabled

    @property
    def config_version(self) -> str:
        """当前生效 model_config_version（复现指纹与回滚锚点）。"""
        return self._config.model_config_version

    def reload(self, path: str) -> str:
        """热加载：校验通过即原子替换生效配置；失败冻结旧版本并告警（绝不半加载）。

        Args:
            path: 新版 yaml 路径。

        Returns:
            新生效 model_config_version。

        Raises:
            CoreError: 新配置校验失败（旧版本保持生效）。
        """
        try:
            fresh = load_config(path)
        except CoreError:
            logger.exception("providers config reload failed; freeze current version")
            raise
        # ADR-030：热加载同样走密钥预解析策略（链首缺失拒载冻结旧版本）。
        disabled = self._preresolve_keys(fresh)
        self._config = fresh
        self._disabled_providers = disabled
        self._adapters = {
            name: OpenAICompatAdapter(provider)
            for name, provider in fresh.providers.items()
            if name not in disabled
        }
        return fresh.model_config_version

    def _chain_for(self, tier: str) -> list[str]:
        """档内有序备选链（缺失档位 fail-fast，CONTRACT_MISMATCH）。

        ADR-030：被禁用供应商（key 缺失）的候选在运行链中剔除——配置层链
        保持完整（单一事实来源），运行层如实收窄。
        """
        chain = self._config.fallback_chain.get(tier)  # type: ignore[call-overload]
        if not chain:
            raise CoreError.business("CONTRACT_MISMATCH", "empty fallback chain", tier)
        usable = [
            mid for mid in chain
            if self._provider_of(mid) not in self._disabled_providers
        ]
        if not usable:
            raise CoreError.business("CONTRACT_MISMATCH", "empty fallback chain", tier)
        return usable

    def _provider_of(self, model_id: str) -> str | None:
        """按 model_id 返回归属 provider 名（未登记返回 None，由调用方兜底）。"""
        for pname, provider in self._config.providers.items():
            if model_id in provider.models:
                return pname
        return None

    def _locate(self, model_id: str) -> tuple[str, ModelEntry]:
        """按 model_id 定位 (provider_name, 条目)（启动已校验，此处防御再查）。"""
        for pname, provider in self._config.providers.items():
            entry = provider.models.get(model_id)
            if entry is not None:
                return pname, entry
        raise CoreError.business("CONTRACT_MISMATCH", "model not registered", model_id)

    def _params_of(self, entry: ModelEntry) -> dict[str, float | int]:
        """把 yaml 采样参数摊平为 ProviderRequest.params 形态。"""
        return {
            "temperature": entry.params.temperature,
            "max_tokens": entry.params.max_tokens,
            "timeout_s": entry.params.timeout_s,
        }

    def resolve(self, tier: str) -> ResolvedChoice:
        """纯函数解析（I3）：tier → 首选 provider/model + 参数 + 能力快照。

        注意：resolve 只做档位解析，不含 vision 门禁（§3.4 D 的带图跳过在
        complete 逐候选执行时生效）；resolve 结论供诊断/指纹展示，不直接外呼。
        O13（trace_id 透传）与门禁前置化随真实供应商演练收敛。

        Raises:
            CoreError: 未知档位 / 链为空（CONTRACT_MISMATCH）。
        """
        chain = self._chain_for(tier)
        model_id = chain[0]
        pname, entry = self._locate(model_id)
        capability = self._config.capability_matrix[model_id]
        return ResolvedChoice(
            provider=pname,
            model_id=model_id,
            params=self._params_of(entry),
            capability=dict(capability.model_dump()),
        )

    def complete(
        self,
        messages: list[Message],
        tier: str,
        stream: bool,
        tools: list[JsonObject] | None = None,
    ) -> ModelOutput:
        """按档解析并调用；基础设施故障沿档内链降级（流程 A step7 / 流程 C）。

        tools：原生 function calling 工具表（ADR-030）——候选模型无 per-model
        FC 门禁字段（能力矩阵未登记），原样透传由供应商端裁决；流式+tools 的
        delta 聚合未实现（M03 诚实限制），调用方须以非流式消费 FC 结果。
        """
        chain = self._chain_for(tier)
        has_image = any(m.image_ref for m in messages)
        last_error: CoreError | None = None
        for index, model_id in enumerate(chain):
            pname, entry = self._locate(model_id)
            capability = self._config.capability_matrix[model_id]
            # §3.4 D vision 门禁：带附件视觉输入但该模型 vision=false → 跳过该候选
            if has_image and not capability.vision:
                logger.warning(
                    "vision input but model %s lacks vision; skip candidate", model_id
                )
                last_error = CoreError.infra(
                    ReasonCode.MODEL_ERROR, "no vision-capable candidate"
                )
                continue
            adapter = self._adapters[pname]
            req = ProviderRequest(
                messages=list(messages),
                model_id=model_id,
                params=self._params_of(entry),
                tier=tier,
                stream=stream,
                tools=tools,
            )
            try:
                _t0 = time.monotonic()
                out = adapter.complete(req)
                latency_ms = int((time.monotonic() - _t0) * 1000)
                # 供应商名/耗时回填（2026-11-29 可观测收口）：正常调用也可见走了
                # 哪家供应商、花了多久（此前仅降级 notice 才露 provider 名）。
                out.provider = pname
                out.latency_ms = latency_ms
                logger.info(
                    "model call: provider=%s model=%s latency_ms=%d in=%d out=%d cached=%d",
                    pname, model_id, latency_ms,
                    out.usage.input_tokens, out.usage.output_tokens,
                    out.usage.cached_tokens,
                )
            except CoreError as exc:
                # §3.4 C：只有基础设施故障（retryable）才沿链降级；业务/配置错误
                # （retryable=False，如密钥缺失 CONTRACT_MISMATCH）立即上抛，
                # 绝不静默换供应商掩盖配置问题（复审 M1）。
                if exc.retryable is False:
                    raise
                last_error = exc
                logger.warning(
                    "provider candidate failed: provider=%s model=%s code=%s",
                    pname, model_id, getattr(exc, "code", ""),
                )
                continue
            if index > 0:
                # 流程 C step2：命中备选 → notice 降级提示（M04 编号，kind 不新增）
                primary_provider, _ = self._locate(chain[0])
                self._emit_notice(
                    "provider fallback engaged", "PROVIDER_FALLBACK",
                    primary_provider, pname,
                )
            if capability.prompt_caching != "none" and out.usage.cached_tokens:
                # 缓存命中可观测（2026-11-29 接线）：供应商声明支持且 usage 回报
                # 命中数时记日志；分账口径仍用全量 input_tokens（命中折扣计价归 M11）。
                logger.info(
                    "prompt cache hit: model=%s cached=%d/%d input tokens",
                    model_id, out.usage.cached_tokens, out.usage.input_tokens,
                )
            return out
        # 流程 C step3：链耗尽 → MODEL_ERROR（上报 M11 由编排层既有语义承担）
        raise last_error or CoreError.infra(
            ReasonCode.MODEL_ERROR, "provider fallback chain exhausted"
        )

    def _emit_notice(
        self, message: str, code: str, from_provider: str, to_provider: str
    ) -> None:
        """降级提示：有 sink 走事件通道，无 sink 只记日志（不做决策）。"""
        logger.warning("provider fallback: %s -> %s (%s)", from_provider, to_provider, code)
        if self._notice_sink is not None:
            self._notice_sink(message, code, from_provider, to_provider)

    def probe_all(self) -> dict[str, str]:
        """对配置内全部 provider 各做一次轻量探测（只上报，决策归 M11）。

        Returns:
            provider 名 → 健康三值字符串；探测异常在 adapter 内收敛为
            UNAVAILABLE，不上抛。
        """
        return {
            name: adapter.health_check()
            for name, adapter in self._adapters.items()
        }


def build_registry_gateway(
    path: str,
    *,
    notice_sink: NoticeSink | None = None,
) -> ProviderRegistryGateway:
    """从 yaml 路径构造生产网关（load fail-fast，I2）。

    Args:
        path: ``model_providers.yaml`` 路径。
        notice_sink: 降级提示回调。

    Returns:
        可注入 Deps.model 的分档网关。
    """
    return ProviderRegistryGateway(load_config(path), notice_sink=notice_sink)


__all__ = ["NoticeSink", "ProviderRegistryGateway", "build_registry_gateway"]
