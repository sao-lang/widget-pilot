"""真实模型测试套件（硅基流动，2026-11-27）。

门控：SILICONFLOW_API_KEY 未设置时整目录 skip（零成本环境不跑）。
预算护栏：所有调用经 UsageTracker 记账到 docs/真实环境测试/usage_log.jsonl，
累计费用超 BUDGET_CAP_CNY 时后续用例跳过（防失控烧钱）。
网络纪律：本机代理断流 api.siliconflow.cn——进程启动即注入 NO_PROXY。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_NO_PROXY = "api.siliconflow.cn"
_existing = os.environ.get("NO_PROXY", "")
if _NO_PROXY not in _existing:
    os.environ["NO_PROXY"] = f"{_existing},{_NO_PROXY}".lstrip(",")
    os.environ["no_proxy"] = os.environ["NO_PROXY"]

_API_KEY = os.getenv("SILICONFLOW_API_KEY", "")
if not _API_KEY:
    pytest.skip("SILICONFLOW_API_KEY 未设置：真实模型测试跳过", allow_module_level=True)

os.environ["SILICONFLOW_API_KEY"] = _API_KEY
_REPO = Path(__file__).resolve().parents[2]
_PROVIDERS_YAML = _REPO / "infra" / "deploy" / "model_providers.yaml"
_RESULT_DIR = _REPO / "docs" / "真实环境测试"
_USAGE_LOG = _RESULT_DIR / "usage_log.jsonl"
_RESULT_DIR.mkdir(parents=True, exist_ok=True)

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"
REDIS_URL = "redis://127.0.0.1:6379/0"
BUDGET_CAP_CNY = 18.0
_UNIT_PRICES: dict[str, tuple[float, float]] = {
    "Qwen/Qwen3-8B": (0.5, 1.0),
    "zai-org/GLM-5.3-Flash": (0.8, 2.8),
    "Qwen/Qwen3-Coder-30B-A3B-Instruct": (0.7, 2.8),
    "deepseek-ai/DeepSeek-V4.1-Flash": (2.0, 8.0),
    "deepseek-ai/DeepSeek-V4-Pro": (4.5, 13.5),
    "Qwen/Qwen3-Embedding-0.6B": (0.5, 0.5),
    "Qwen/Qwen3-Reranker-0.6B": (0.5, 0.5),
    "Qwen/Qwen3-VL-8B-Instruct": (0.5, 2.0),
}


class UsageTracker:
    """逐调用记账：model/in/out tokens/延迟/估算费用，累计超预算即抛 StopIteration 语义。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.total_cny = 0.0
        self.total_in = 0
        self.total_out = 0
        self.calls = 0

    def record(self, model: str, usage: object, latency_s: float, label: str) -> float:
        usage_d = getattr(usage, "__dict__", None) or (usage if isinstance(usage, dict) else {})
        tin = int(usage_d.get("input_tokens", 0) or 0)
        tout = int(usage_d.get("output_tokens", 0) or 0)
        pin, pout = _UNIT_PRICES.get(model, (1.0, 1.0))
        cost = (tin * pin + tout * pout) / 1_000_000
        self.total_cny += cost
        self.total_in += tin
        self.total_out += tout
        self.calls += 1
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(
                f'{{"label":"{label}","model":"{model}","in":{tin},"out":{tout},'
                f'"latency_s":{latency_s:.2f},"cost_cny":{cost:.5f}}}\n'
            )
        if self.total_cny > BUDGET_CAP_CNY:
            raise RuntimeError(f"预算超限：累计 ¥{self.total_cny:.2f} > ¥{BUDGET_CAP_CNY}")
        return cost


@pytest.fixture(scope="session")
def tracker() -> UsageTracker:
    if _USAGE_LOG.exists():
        _USAGE_LOG.unlink()
    return UsageTracker(_USAGE_LOG)


@pytest.fixture(scope="session")
def providers_yaml() -> Path:
    return _PROVIDERS_YAML


@pytest.fixture(scope="session")
def gateway():
    from packages.agent_core.model.providers.registry import build_registry_gateway

    os.environ.setdefault(
        "WIDGETPILOT_MODEL_PROVIDERS", str(_PROVIDERS_YAML)
    )
    return build_registry_gateway(str(_PROVIDERS_YAML))


def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


import json


def write_results(name: str, payload: dict) -> Path:
    out = _RESULT_DIR / name
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def read_usage_summary() -> dict:
    rows = _load_jsonl(_USAGE_LOG)
    return {
        "calls": len(rows),
        "total_in": sum(r.get("in", 0) for r in rows),
        "total_out": sum(r.get("out", 0) for r in rows),
        "total_cny": round(sum(r.get("cost_cny", 0) for r in rows), 3),
        "rows": rows,
    }
