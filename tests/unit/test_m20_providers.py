"""M20 Provider 接入层单测（设计 §8.2 W1-W7/W11-W12 口径，CI 零外呼 I11）。

故障注入用文件内可脚本化 fake adapter（test-only，非源码桩）；不真实外呼。
fail-fast 语义（I2）与 resolve 纯函数（I3）是本文件核心断言。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from packages.agent_core.errors import CoreError
from packages.agent_core.model.providers.config import load_config, resolve_tier
from packages.agent_core.model.providers.protocol import ProviderRequest
from packages.agent_core.model.providers.registry import ProviderRegistryGateway
from packages.agent_core.types import Message, ModelOutput, Usage
from packages.contracts.enums import ModelTier


def _write_config(tmp_path: Path, text: str) -> str:
    """写临时 yaml 并返回路径（测试装配助手）。"""
    p = tmp_path / "model_providers.yaml"
    p.write_text(text, encoding="utf-8")
    return str(p)


_VALID_YAML = """
schema_version: "1.0"
model_config_version: "v7"
providers:
  provider_a:
    name: provider_a
    wire_api: "chat_completions"
    base_url: "https://api.provider-a.com/v1"
    api_key_ref: "env:PROVIDER_A_API_KEY"
    models:
      pa-mini:
        tier_mapping: ["cheap", "standard"]
        model_version: "2026-06"
        params: { temperature: 0, max_tokens: 8192, timeout_s: 45 }
      pa-core:
        tier_mapping: ["frontier"]
        model_version: "2026-06"
        params: { temperature: 0, max_tokens: 16384, timeout_s: 60 }
  provider_b:
    name: provider_b
    wire_api: "chat_completions"
    base_url: "https://api.provider-b.com/v1"
    api_key_ref: "env:PROVIDER_B_API_KEY"
    models:
      pb-sonnet:
        tier_mapping: ["standard"]
        model_version: "4.0"
        params: { temperature: 0, max_tokens: 16384, timeout_s: 60 }
capability_matrix:
  pa-mini:
    context_window: 128000
    max_output_tokens: 8192
    json_mode: "prompt_only"
    vision: false
    prompt_caching: "none"
    cost_per_1m: { input: 0.10, output: 0.40 }
  pa-core:
    context_window: 128000
    max_output_tokens: 16384
    json_mode: "prompt_only"
    vision: true
    prompt_caching: "none"
    cost_per_1m: { input: 1.00, output: 5.00 }
  pb-sonnet:
    context_window: 128000
    max_output_tokens: 16384
    json_mode: "prompt_only"
    vision: true
    prompt_caching: "none"
    cost_per_1m: { input: 1.00, output: 5.00 }
fallback_chain:
  frontier: ["pa-core"]
  standard: ["pa-mini", "pb-sonnet"]
  cheap: ["pa-mini"]
"""

_OK = ModelOutput(
    content="fine", usage=Usage(input_tokens=1, output_tokens=1), tier=ModelTier.STANDARD, raw={}
)


class _ScriptedAdapter:
    """可脚本化 fake adapter（故障注入；test-only，非源码桩）。"""

    def __init__(self, results: list[object]) -> None:
        self._results = results
        self.calls = 0

    def complete(self, req: ProviderRequest) -> object:
        self.calls += 1
        item = self._results[min(self.calls - 1, len(self._results) - 1)]
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture()
def _provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """yaml 入口启动期 fail-fast（复审 M2）：构造网关前预置两个 provider 的密钥。"""
    monkeypatch.setenv("PROVIDER_A_API_KEY", "k-a")
    monkeypatch.setenv("PROVIDER_B_API_KEY", "k-b")


def test_load_config_ok_and_resolve_is_pure(tmp_path: Path) -> None:
    """W7/I3：同 tier + 同配置版本 resolve 100 次结论一致；解析结果正确。"""
    path = _write_config(tmp_path, _VALID_YAML)
    cfg = load_config(path)
    pname, entry = resolve_tier(cfg, "standard")
    for _ in range(100):
        assert resolve_tier(cfg, "standard") == (pname, entry)
    assert pname == "provider_a"
    assert entry.params.max_tokens == 8192
    assert resolve_tier(cfg, "frontier")[0] == "provider_a"


def test_matrix_missing_rejects_startup(tmp_path: Path) -> None:
    """W6/I2：tier_mapping 指向的 model_id 不在矩阵 → 拒绝启动 CONTRACT_MISMATCH。"""
    broken = _VALID_YAML.replace(
        "  pa-mini:\n    context_window: 128000", "  pa-ghost:\n    context_window: 128000"
    )
    path = _write_config(tmp_path, broken)
    with pytest.raises(CoreError) as exc:
        load_config(path)
    assert exc.value.code == "CONTRACT_MISMATCH"


def test_api_key_ref_prefix_enforced(tmp_path: Path) -> None:
    """硬规则③：api_key_ref 不带 env:/secret:// 前缀 → 校验失败（密钥不落配置）。"""
    broken = _VALID_YAML.replace('"env:PROVIDER_A_API_KEY"', "sk-plaintext-key")
    path = _write_config(tmp_path, broken)
    with pytest.raises(CoreError) as exc:
        load_config(path)
    assert exc.value.code == "CONTRACT_MISMATCH"


def test_http_base_url_enforced(tmp_path: Path) -> None:
    """硬规则④（SSRF guard）：base_url 非 HTTPS → 校验失败。"""
    broken = _VALID_YAML.replace(
        "https://api.provider-a.com/v1", "http://api.provider-a.com/v1"
    )
    path = _write_config(tmp_path, broken)
    with pytest.raises(CoreError) as exc:
        load_config(path)
    assert exc.value.code == "CONTRACT_MISMATCH"


def test_responses_wire_rejected_until_implemented(tmp_path: Path) -> None:
    """硬规则⑥/v1.4 占位：wire_api=responses 本轮未实现 → 拒绝启动（不静默降级）。"""
    broken = _VALID_YAML.replace('wire_api: "chat_completions"', 'wire_api: "responses"')
    path = _write_config(tmp_path, broken)
    with pytest.raises(CoreError) as exc:
        load_config(path)
    assert exc.value.code == "CONTRACT_MISMATCH"


def test_fallback_chain_engages_next_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _provider_keys: None
) -> None:
    """W11：首选基础设施故障 → 链内下一项接管；notice 产生一次（I6：不触碰业务回边）。"""
    path = _write_config(tmp_path, _VALID_YAML)
    gateway = ProviderRegistryGateway(load_config(path))
    scripted = _ScriptedAdapter(
        [CoreError.infra("MODEL_ERROR", "HTTP 503"), _OK]
    )
    monkeypatch.setattr(
        gateway, "_adapters", {"provider_a": scripted, "provider_b": scripted}
    )
    notices: list[tuple[str, str, str, str]] = []
    gateway._notice_sink = lambda m, c, f, t: notices.append((m, c, f, t))
    out = gateway.complete([Message("user", "hi")], "standard", False)
    assert out.content == "fine"
    assert scripted.calls == 2  # 首选失败 + 备选成功（有界，I7）
    assert len(notices) == 1


def test_fallback_chain_exhaustion_raises_model_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _provider_keys: None
) -> None:
    """W12/I7：链耗尽 → MODEL_ERROR，总尝试次数 = 链长（有界）。"""
    path = _write_config(tmp_path, _VALID_YAML)
    gateway = ProviderRegistryGateway(load_config(path))
    scripted = _ScriptedAdapter([CoreError.infra("MODEL_ERROR", "HTTP 503")])
    monkeypatch.setattr(
        gateway, "_adapters", {"provider_a": scripted, "provider_b": scripted}
    )
    with pytest.raises(CoreError) as exc:
        gateway.complete([Message("user", "hi")], "standard", False)
    assert exc.value.code == "MODEL_ERROR"
    assert scripted.calls == 2  # 链长 = 2（档内逐项一次尝试，M03 内核层有界重试）


def test_vision_gate_skips_non_vision_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _provider_keys: None
) -> None:
    """§3.4 D：带图请求 + vision=false 首选 → 跳过该候选走链内支持项。"""
    path = _write_config(tmp_path, _VALID_YAML)
    gateway = ProviderRegistryGateway(load_config(path))
    # 把 standard 链首换成 vision=false 的 pa-mini（pa-mini tier_mapping 已含 standard）
    cfg = gateway._config.model_copy(deep=True)
    cfg.fallback_chain["standard"] = ["pa-mini", "pb-sonnet"]
    gateway._config = cfg
    a = _ScriptedAdapter([_OK])
    b = _ScriptedAdapter([_OK])
    monkeypatch.setattr(gateway, "_adapters", {"provider_a": a, "provider_b": b})
    out = gateway.complete(
        [Message("user", "看图", image_ref="data:image/webp;base64,x")],
        "standard", False,
    )
    assert out.content == "fine"
    assert a.calls == 0  # vision=false 首选被跳过
    assert b.calls == 1  # 链内 vision=true 候选接管


def test_params_exceeding_capability_rejected(tmp_path: Path) -> None:
    """B1（复审）：params.max_tokens 超过矩阵 max_output_tokens → 拒绝启动。"""
    broken = _VALID_YAML.replace(
        "params: { temperature: 0, max_tokens: 8192, timeout_s: 45 }",
        "params: { temperature: 0, max_tokens: 999999, timeout_s: 45 }",
    )
    path = _write_config(tmp_path, broken)
    with pytest.raises(CoreError) as exc:
        load_config(path)
    assert exc.value.code == "CONTRACT_MISMATCH"


def test_business_error_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _provider_keys: None
) -> None:
    """M1（复审）：业务/配置错误（retryable=False）立即上抛，绝不静默换供应商。"""
    path = _write_config(tmp_path, _VALID_YAML)
    gateway = ProviderRegistryGateway(load_config(path))
    scripted = _ScriptedAdapter([CoreError.business("CONTRACT_MISMATCH", "bad key", "")])
    monkeypatch.setattr(
        gateway, "_adapters", {"provider_a": scripted, "provider_b": scripted}
    )
    with pytest.raises(CoreError) as exc:
        gateway.complete([Message("user", "hi")], "standard", False)
    assert exc.value.code == "CONTRACT_MISMATCH"
    assert scripted.calls == 1  # 未沿链降级


def test_gateway_startup_resolves_keys_fail_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M2（复审）：yaml 入口密钥缺失 → 构造即抛（不带病启动到首个请求）。"""
    monkeypatch.delenv("PROVIDER_A_API_KEY", raising=False)
    monkeypatch.delenv("PROVIDER_B_API_KEY", raising=False)
    path = _write_config(tmp_path, _VALID_YAML)
    with pytest.raises(CoreError):
        ProviderRegistryGateway(load_config(path))


def test_secondary_provider_key_missing_disabled_not_fatal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ADR-030 密钥策略：链中备选供应商 key 缺失 → 告警禁用不拒启，运行链剔除。"""
    monkeypatch.setenv("PROVIDER_A_API_KEY", "k-a")
    monkeypatch.delenv("PROVIDER_B_API_KEY", raising=False)
    path = _write_config(tmp_path, _VALID_YAML)
    gateway = ProviderRegistryGateway(load_config(path))
    assert gateway._disabled_providers == {"provider_b"}
    # 运行链收窄：standard 只剩链首 pa-mini（pb-sonnet 剔除）
    assert gateway._chain_for("standard") == ["pa-mini"]
    scripted = _ScriptedAdapter([_OK])
    monkeypatch.setattr(gateway, "_adapters", {"provider_a": scripted})
    out = gateway.complete([Message("user", "hi")], "standard", False)
    assert out.content == "fine" and scripted.calls == 1


def test_primary_provider_key_missing_rejects_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ADR-030 密钥策略：链首供应商 key 缺失 → 拒绝启动（fail-fast 保留）。"""
    monkeypatch.delenv("PROVIDER_A_API_KEY", raising=False)
    monkeypatch.setenv("PROVIDER_B_API_KEY", "k-b")
    path = _write_config(tmp_path, _VALID_YAML)
    with pytest.raises(CoreError):
        ProviderRegistryGateway(load_config(path))


# ---- prompt caching 接线（2026-11-29）：能力声明随 provider 配置，命中可观测 ----
def test_adapter_capabilities_prompt_caching_config_driven(tmp_path: Path) -> None:
    """capabilities().prompt_caching 随 provider 配置声明（不再硬编码 none）。"""
    from packages.agent_core.model.providers.adapter_openai_compat import (
        OpenAICompatAdapter,
    )

    cfg = load_config(_write_config(tmp_path, _VALID_YAML))
    adapter = OpenAICompatAdapter(cfg.providers["provider_a"])
    assert adapter.capabilities().prompt_caching == "none"  # 缺省 none

    auto_yaml = _VALID_YAML.replace(
        'api_key_ref: "env:PROVIDER_A_API_KEY"',
        'api_key_ref: "env:PROVIDER_A_API_KEY"\n    prompt_caching: "auto"',
    )
    cfg_auto = load_config(_write_config(tmp_path, auto_yaml))
    adapter_auto = OpenAICompatAdapter(cfg_auto.providers["provider_a"])
    assert adapter_auto.capabilities().prompt_caching == "auto"


def test_registry_logs_cache_hit_when_declared_and_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _provider_keys: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """供应商声明 auto 且 usage 回报命中 → 记缓存命中日志；未上报则不记。"""
    import logging

    auto_yaml = _VALID_YAML.replace(
        'api_key_ref: "env:PROVIDER_A_API_KEY"',
        'api_key_ref: "env:PROVIDER_A_API_KEY"\n    prompt_caching: "auto"',
    ).replace(
        'prompt_caching: "none"', 'prompt_caching: "auto"'  # per-model 矩阵同步声明
    )
    path = _write_config(tmp_path, auto_yaml)
    gateway = ProviderRegistryGateway(load_config(path))

    cached_out = ModelOutput(
        content="fine",
        usage=Usage(input_tokens=100, output_tokens=8, cached_tokens=64),
        tier=ModelTier.STANDARD,
        raw={},
    )
    monkeypatch.setattr(
        gateway, "_adapters", {"provider_a": _ScriptedAdapter([cached_out])}
    )
    with caplog.at_level(logging.INFO, logger="packages.agent_core.model.providers.registry"):
        gateway.complete([Message("user", "hi")], "standard", False)
    assert any("prompt cache hit" in r.message for r in caplog.records)

    # 供应商未上报命中（cached_tokens=0）→ 不记日志
    plain_out = ModelOutput(
        content="fine", usage=Usage(input_tokens=100, output_tokens=8),
        tier=ModelTier.STANDARD, raw={},
    )
    monkeypatch.setattr(
        gateway, "_adapters", {"provider_a": _ScriptedAdapter([plain_out])}
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="packages.agent_core.model.providers.registry"):
        gateway.complete([Message("user", "hi")], "standard", False)
    assert not any("prompt cache hit" in r.message for r in caplog.records)
