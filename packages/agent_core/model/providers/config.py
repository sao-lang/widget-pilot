"""M20 供应商配置 schema 与校验（设计 §6.2【契约约定】）。

purity-exempt-file: "not implemented" 字样是 fail-fast 诚实缺口声明（v1.4 responses
wire / secret:// 未实现即拒绝启动，设计 §6.2 硬规则⑥与缺口文档 G9/O5 登记），
非 fake 实现或测试桩。

`model_providers.yaml` 是供应商配置单一事实来源；Pydantic v2 严格校验 +
§6.2 硬规则①-⑥全量校验，矩阵缺失 / schema 非法 / 密钥引用非法 → 拒绝启动
（不变量 I2 fail-fast）。密钥永不落配置文件：`api_key_ref` 只引用
`env:*` / `secret://*`（R9）；`secret://` 解析本轮未实现（fail-fast，缺口登记）。
"""
from __future__ import annotations

import os
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

from packages.agent_core.errors import CoreError
from packages.agent_core.types import JsonObject
from packages.contracts.enums import ModelTier

_TIER_KEYS = ("cheap", "standard", "frontier")
_KEY_REF_PREFIXES = ("env:", "secret://")
_SSE_QUIRKS = frozenset(
    {"crlf_frames", "no_done_marker", "usage_in_final_frame", "comment_keepalive"}
)


class _Strict(BaseModel):
    """schema 严格基类：禁止未声明字段（配置漂移 fail-fast）。"""

    model_config = ConfigDict(extra="forbid")


class CostPair(_Strict):
    """每 1M token 单价（USD；X4 计价 / M11 分账来源，消费接线登记缺口）。"""

    input: float = Field(ge=0)
    output: float = Field(ge=0)


class ModelParams(_Strict):
    """采样参数（temperature=0 复现优先，M07 §6.3 口径）。"""

    temperature: float = Field(default=0, ge=0, le=2)
    max_tokens: int = Field(gt=0)
    timeout_s: int = Field(default=60, gt=0)


class ModelEntry(_Strict):
    """provider 下单个 model 条目。"""

    tier_mapping: list[Literal["cheap", "standard", "frontier"]] = Field(min_length=1)
    model_version: str = ""
    params: ModelParams = Field(default_factory=lambda: ModelParams(max_tokens=8192))


class ProviderConfig(_Strict):
    """单个供应商配置（§6.2 providers.*）。"""

    name: str
    wire_api: Literal["chat_completions", "responses"] = "chat_completions"
    base_url: str
    api_key_ref: str
    max_concurrency: int = Field(default=8, gt=0)
    # provider 级 wire 声明（2026-11-29 接线）：auto=服务端自动上下文缓存
    # （命中数从 usage 回报）；explicit=需请求参数注入（当前无供应商使用）；
    # none=不支持。per-model 门禁以 capability_matrix.prompt_caching 为准。
    prompt_caching: Literal["auto", "explicit", "none"] = "none"
    models: dict[str, ModelEntry] = Field(min_length=1)

    @field_validator("base_url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        """硬规则④：仅 HTTPS（防 SSRF）；域名白名单上线项登记缺口文档。"""
        if not v.startswith("https://"):
            raise ValueError("base_url must be https:// (SSRF guard)")
        return v

    @field_validator("api_key_ref")
    @classmethod
    def _key_ref_prefix(cls, v: str) -> str:
        """硬规则③：api_key_ref 只允许 env:*/secret:// 前缀。"""
        if not v.startswith(_KEY_REF_PREFIXES):
            raise ValueError("api_key_ref must start with env: or secret://")
        return v


class CapabilityEntry(_Strict):
    """能力矩阵条目（§6.3 ModelCapability）；矩阵缺失即拒绝启动（I2）。"""

    context_window: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    json_mode: Literal["native", "prompt_only"] = "prompt_only"
    vision: bool = False
    prompt_caching: Literal["auto", "explicit", "none"] = "none"
    cost_per_1m: CostPair
    latency_class: Literal["fast", "normal", "slow"] = "normal"
    sse_quirks: list[str] = Field(default_factory=list)
    usage_fields_extra: list[str] = Field(default_factory=list)
    data_residency: str = ""

    @field_validator("sse_quirks")
    @classmethod
    def _quirk_values(cls, v: list[str]) -> list[str]:
        """sse_quirks 值域白名单（§6.5；未登记 quirk 触发 MODEL_ERROR 而非静默错帧）。"""
        bad = [q for q in v if q not in _SSE_QUIRKS]
        if bad:
            raise ValueError(f"unknown sse_quirks: {bad}")
        return v


class EmbeddingProvider(_Strict):
    """embedding 供应商配置（§6.4）；切换必走 §3.4 E 六步（I10 绑定）。

    rerank/NER 与 embedding 可共端点也可独立模型：``rerank_model_id`` /
    ``ner_model_id`` 缺省回落 ``model_id``（M5 复审修复——真实部署中
    rerank（bge-reranker 等）常与 embedding 不同 id，须显式登记）。
    """

    name: str
    base_url: str
    api_key_ref: str
    model_id: str
    dim: int = Field(gt=0)
    cost_per_1m_tokens: float = Field(default=0, ge=0)
    rerank_model_id: str = ""
    ner_model_id: str = ""

    @field_validator("base_url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("base_url must be https:// (SSRF guard)")
        return v

    @field_validator("api_key_ref")
    @classmethod
    def _key_ref_prefix(cls, v: str) -> str:
        if not v.startswith(_KEY_REF_PREFIXES):
            raise ValueError("api_key_ref must start with env: or secret://")
        return v


class ModelProvidersConfig(_Strict):
    """`model_providers.yaml` 顶层 schema。"""

    schema_version: Literal["1.0"] = "1.0"
    model_config_version: str = Field(min_length=1)
    providers: dict[str, ProviderConfig] = Field(min_length=1)
    capability_matrix: dict[str, CapabilityEntry] = Field(min_length=1)
    fallback_chain: dict[Literal["cheap", "standard", "frontier"], list[str]]
    embedding_providers: dict[str, EmbeddingProvider] = Field(default_factory=dict)
    embedding_active: str | None = None


def load_config(path: str) -> ModelProvidersConfig:
    """加载并全量校验 yaml（硬规则①-⑥；违反即 CONTRACT_MISMATCH 拒绝启动）。

    Args:
        path: model_providers.yaml 路径。

    Returns:
        校验通过的配置对象（冻结语义由调用方保证不热改）。

    Raises:
        CoreError: schema 非法 / 硬规则违反（code=CONTRACT_MISMATCH）。
    """
    import yaml

    try:
        raw = cast(JsonObject, yaml.safe_load(_read_text(path)))
    except OSError as exc:
        raise CoreError.business("CONTRACT_MISMATCH", "providers config unreadable", str(exc)) from exc
    except yaml.YAMLError as exc:  # purity-exempt: yaml 语法错误收敛为契约错误码（统一错误口径）
        raise CoreError.business("CONTRACT_MISMATCH", "providers yaml parse error", str(exc)) from exc
    try:
        cfg = ModelProvidersConfig.model_validate(raw)
    except ValueError as exc:
        raise CoreError.business("CONTRACT_MISMATCH", "providers schema invalid", str(exc)) from exc
    _validate_hard_rules(cfg)
    return cfg


def _read_text(path: str) -> str:
    """读文件文本（独立小函数便于测试注入）。"""
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _validate_hard_rules(cfg: ModelProvidersConfig) -> None:
    """§6.2 硬规则①②⑤ + 模型/矩阵交叉校验（③④由字段校验器承担）。"""
    for pname, provider in cfg.providers.items():
        # 硬规则⑥（v1.4 占位）：responses wire 本轮只冻结 schema 未实现 adapter，
        # 选 responses 即拒绝启动（缺口登记，不静默当 chat_completions 用）。
        if provider.wire_api == "responses":
            raise CoreError.business(  # purity-exempt: fail-fast 语义声明（v1.4 设计占位），非 fake 实现
                "CONTRACT_MISMATCH",
                "wire_api=responses adapter not implemented (v1.4 design placeholder)",
                pname,
            )
        for mid, entry in provider.models.items():
            if mid not in cfg.capability_matrix:
                raise CoreError.business(
                    "CONTRACT_MISMATCH", "model missing in capability_matrix", mid
                )
            cap = cfg.capability_matrix[mid]
            if entry.params.max_tokens > cap.max_output_tokens:
                raise CoreError.business(
                    "CONTRACT_MISMATCH",
                    "params.max_tokens exceeds capability max_output_tokens",
                    mid,
                )
            # tier_mapping 引用的档位必须被 fallback_chain 覆盖（一致性）
            for tier in entry.tier_mapping:
                if tier not in cfg.fallback_chain or not cfg.fallback_chain[tier]:
                    raise CoreError.business(
                        "CONTRACT_MISMATCH", "tier missing in fallback_chain", tier
                    )
        if pname != provider.name:
            raise CoreError.business(
                "CONTRACT_MISMATCH", "provider key/name mismatch", pname
            )
    # 硬规则②：fallback_chain 引用的 model_id 必须登记且 tier_mapping 包含该档
    for tier, chain in cfg.fallback_chain.items():
        for mid in chain:
            owner = _find_provider_of(cfg, mid)
            if owner is None:
                raise CoreError.business(
                    "CONTRACT_MISMATCH", "fallback_chain model not registered", mid
                )
            if tier not in owner.tier_mapping:
                raise CoreError.business(
                    "CONTRACT_MISMATCH", "fallback_chain model lacks tier_mapping", mid
                )
    # 硬规则⑤：三档 fallback_chain 均不得为空（Pydantic 已保证键存在，这里防空链）
    for tier_key in _TIER_KEYS:
        if not cfg.fallback_chain.get(tier_key):  # type: ignore[typeddict-item]
            raise CoreError.business(
                "CONTRACT_MISMATCH", "fallback_chain empty for tier", tier_key
            )
    # embedding 绑定：embedding_active 必须指向已登记条目
    if cfg.embedding_active is not None and cfg.embedding_active not in cfg.embedding_providers:
        raise CoreError.business(
            "CONTRACT_MISMATCH", "embedding_active not registered", cfg.embedding_active
        )
    for ename, emb in cfg.embedding_providers.items():
        if ename != emb.name:  # 同 ProviderConfig key/name 一致性（复审 Minor）
            raise CoreError.business(
                "CONTRACT_MISMATCH", "embedding key/name mismatch", ename
            )


def _find_provider_of(cfg: ModelProvidersConfig, model_id: str) -> ModelEntry | None:
    """按 model_id 找到登记它的 provider models 条目。"""
    for provider in cfg.providers.values():
        entry = provider.models.get(model_id)
        if entry is not None:
            return entry
    return None


def resolve_api_key(api_key_ref: str) -> str:
    """解析密钥引用（R9：密钥只在进程内存解析，不落日志/配置）。

    `env:NAME` → os.environ；`secret://` 本轮未接 secret manager，fail-fast
    （缺口登记）。解析失败（env 缺失）即抛错，不降级为无密钥运行。

    Raises:
        CoreError: 引用形式非法 / env 未设置 / secret:// 未实现。
    """
    if api_key_ref.startswith("secret://"):
        raise CoreError.business(  # purity-exempt: 未实现即 fail-fast 的诚实缺口声明，非 fake
            "CONTRACT_MISMATCH", "secret:// refs not implemented yet", api_key_ref
        )
    if not api_key_ref.startswith("env:"):
        raise CoreError.business("CONTRACT_MISMATCH", "bad api_key_ref", api_key_ref)
    name = api_key_ref[len("env:"):]
    value = os.getenv(name, "")
    if not value:
        raise CoreError.business(
            "CONTRACT_MISMATCH", f"env var for api_key_ref not set: {name}", api_key_ref
        )
    return value


def resolve_tier(cfg: ModelProvidersConfig, tier: str) -> tuple[str, ModelEntry]:
    """纯函数解析（I3）：tier → fallback_chain 首个登记该档的 model_id。

    Args:
        cfg: 已校验配置。
        tier: 契约档位字符串（cheap/standard/frontier）。

    Returns:
        (provider_name, model_entry)。

    Raises:
        CoreError: 未知档位（CONTRACT_MISMATCH）。
    """
    try:
        tier_value = ModelTier(tier)
    except ValueError as exc:
        raise CoreError.business("CONTRACT_MISMATCH", "unknown model tier", tier) from exc
    chain = cfg.fallback_chain.get(tier_value.value, [])
    if not chain:
        raise CoreError.business("CONTRACT_MISMATCH", "empty fallback chain", tier)
    for mid in chain:
        for pname, provider in cfg.providers.items():
            entry = provider.models.get(mid)
            if entry is not None and tier_value.value in entry.tier_mapping:
                return pname, entry
    raise CoreError.business("CONTRACT_MISMATCH", "no model serves tier", tier)


def active_embedding(cfg: ModelProvidersConfig) -> EmbeddingProvider | None:
    """返回当前激活 embedding 条目；未配置返回 None（调用方走确定性兜底）。"""
    if cfg.embedding_active is None:
        return None
    return cfg.embedding_providers.get(cfg.embedding_active)
