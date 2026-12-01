"""prompt-hash 响应缓存（§5.2-2）：temperature=0 全链的确定性重放省钱层。

key = sha256(model + tier + messages) **+ run_id**。与文档口径的差异（设计
修正，非实现偏差）：同 run_id 才命中——PEL 重投/replay 的同 run 重放直接
命中缓存（省全价重调）；而用户重试是新 run_id（ADR-009 v0.3），必须真实
重掷模型——若按纯 messages 做 key，重试会命中上次失败的同款输出，重试语义
失效（NO_VERIFIED_BUNDLE 永远复现）。Redis 不可用 → fail-open 直连。
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Final, Protocol, cast

from packages.agent_core.injection import ModelGateway
from packages.agent_core.types import JsonObject, Message, ModelOutput, Usage
from packages.contracts.enums import ModelTier
from services.orchestrator.op_timing import slow_redis_op

logger = logging.getLogger(__name__)

_CACHE_TTL_S: Final[int] = 24 * 3600
"""响应缓存 TTL（§5.2-2：24h；键含 run_id，跨 run 永不串）。"""

_CACHE_KEY_PREFIX: Final[str] = "cache:model-resp:"


def response_cache_key(run_id: str, messages: list[Message], tier: str) -> str:
    """缓存键（确定性）：sha256(model tier + messages 内容 + run_id)。"""
    payload = json.dumps(
        {
            "run_id": run_id,
            "tier": tier,
            "messages": [
                {"role": m.role, "content": m.content} for m in messages
            ],
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return _CACHE_KEY_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


class CacheStore(Protocol):
    """缓存存储窄口（生产 = redis client；get/setex 鸭子兼容，调用点 cast）。"""

    def get(self, name: str) -> bytes | str | None: ...
    def setex(self, name: str, time: int, value: bytes | str) -> object: ...


class CachedModelGateway:
    """ModelGateway 装饰器：run 内确定性重放命中缓存，新 run 真实重掷。"""

    def __init__(
        self, inner: ModelGateway, store: CacheStore, *, ttl_s: int = _CACHE_TTL_S
    ) -> None:
        self._inner = inner
        self._store = store
        self._ttl_s = ttl_s
        self.hits = 0
        """缓存命中计数（观测：重投/重放省钱面）。"""

    def complete(
        self,
        messages: list[Message],
        tier: str,
        stream: bool,
        tools: list[JsonObject] | None = None,
    ) -> ModelOutput:
        """带缓存补全：流式直连不缓存；非流式按 (run_id, tier, messages) 查存。

        tools（ADR-030）：FC 调用不缓存（参数表随请求变化，缓存键未纳入），
        原样透传内层网关——诚实直连，不做假命中。
        """
        from packages.agent_core.loop.run import run_trace_context

        if stream or tools is not None:
            return self._inner.complete(messages, tier, stream=stream, tools=tools)
        run_id = ""
        ctx = run_trace_context.get() if hasattr(run_trace_context, "get") else None
        if isinstance(ctx, tuple) and len(ctx) >= 2:
            run_id = str(ctx[1])
        key = response_cache_key(run_id, messages, tier)
        try:
            with slow_redis_op("model_cache.get", run_id=run_id, tier=tier):
                cached = self._store.get(key)
        except Exception as exc:  # noqa: BLE001 - 缓存读故障 fail-open 直连
            logger.warning("response cache get failed; bypass: %s", exc)
            cached = None
        if cached:
            try:
                doc = json.loads(cached if isinstance(cached, str) else cached.decode("utf-8"))
                self.hits += 1
                return ModelOutput(
                    content=str(doc.get("content", "")),
                    usage=cast(Usage, _usage_from(doc.get("usage", {}))),
                    finish_reason=str(doc.get("finish_reason", "stop")),
                    tier=cast(ModelTier, _tier_from(doc.get("tier", tier))),
                    raw=doc.get("raw", {}) if isinstance(doc.get("raw"), dict) else {},
                    provider=str(doc.get("provider", "")),
                )
            except (ValueError, TypeError, KeyError) as exc:
                logger.warning("response cache decode failed; bypass: %s", exc)
        out = self._inner.complete(messages, tier, stream=False, tools=tools)
        try:
            with slow_redis_op("model_cache.set", run_id=run_id, tier=tier):
                self._store.setex(key, self._ttl_s, json.dumps({
                    "content": out.content,
                    "usage": {
                        "input_tokens": out.usage.input_tokens,
                        "output_tokens": out.usage.output_tokens,
                    },
                    "finish_reason": out.finish_reason,
                    "tier": out.tier.value if hasattr(out.tier, "value") else str(out.tier),
                    "raw": out.raw,
                    "provider": out.provider,
                }, ensure_ascii=False, default=str))
        except Exception as exc:  # noqa: BLE001 - 缓存写故障不影响主链
            logger.warning("response cache set failed; continue: %s", exc)
        return out


def _usage_from(doc: object) -> Usage:
    """从缓存 doc 重建 Usage（形状不符退默认）。"""
    from packages.agent_core.types import Usage

    if not isinstance(doc, dict):
        return Usage()
    try:
        return Usage(
            input_tokens=int(doc.get("input_tokens", 0) or 0),
            output_tokens=int(doc.get("output_tokens", 0) or 0),
        )
    except (TypeError, ValueError):
        return Usage()


def _tier_from(value: object) -> ModelTier:
    """从缓存 doc 重建 ModelTier（未知值回 STANDARD）。"""
    from packages.contracts.enums import ModelTier

    try:
        return ModelTier(str(value))
    except ValueError:
        return ModelTier.STANDARD
