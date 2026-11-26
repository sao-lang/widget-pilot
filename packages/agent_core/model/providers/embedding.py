"""M20 embedding / rerank / NER 真实端点实现（HTTP 直连，D-5 零 SDK）。

实现检索与脱敏侧端口（签名逐字对齐，测试用 mock 显式注入，源码不留桩）：
- ``HttpCorpusEmbedder`` / ``HttpReranker``（services.retriever.ports，M10 检索）
- ``HttpNer``（services.retriever.ports.NerPort，ADR-019 D-1 脱敏追加层）
- ``VectorEndpoint`` 共享 /embeddings 直连助手（M06 L2 Embedder 的
  guardrails 侧适配见 services/guardrails/gateway_ports.py——分层：packages
  不 import services）

无真实端点/密钥时生产不构造（装配层按配置判），保持设计允许的确定性兜底；
相似度统一本地余弦（embed 与 similarity 同版本，I10 绑定由快照版本承担）。
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, cast

from packages.agent_core.errors import CoreError
from packages.agent_core.types import Candidate, JsonValue
from packages.contracts.enums import ReasonCode
from packages.contracts.types import JsonObject

if TYPE_CHECKING:
    from packages.agent_core.model.providers.config import EmbeddingProvider

_EMBEDDINGS_PATH = "/embeddings"
_RERANK_PATH = "/rerank"
_NER_PATH = "/ner"
_HTTP_TIMEOUT_S = 30.0


def _post_json(base_url: str, api_key: str, path: str, body: JsonObject) -> JsonObject:
    """统一 HTTP POST；非 2xx 收敛为 CoreError。

    429/5xx → infra（retryable=True，交上层 RetryPolicy/fallback）；其余 4xx →
    business（retryable=False：鉴权/参数错误重试无意义，拷问 M4 二轮修正——原
    一律 infra 会让 401 空转重试）。
    """
    import httpx

    resp = httpx.post(
        base_url.rstrip("/") + path,
        headers={"Authorization": f"Bearer {api_key}"},
        json=dict(body),
        timeout=_HTTP_TIMEOUT_S,
    )
    if resp.status_code >= 400:
        if resp.status_code in (429, 500, 502, 503, 504):
            raise CoreError.infra(
                ReasonCode.MODEL_ERROR, f"HTTP {resp.status_code}: {resp.text[:200]}"
            )
        raise CoreError.business(
            ReasonCode.MODEL_ERROR.value, f"HTTP {resp.status_code}: {resp.text[:200]}",
            path,
        )
    return cast(JsonObject, resp.json())


def _resolve_key(api_key_ref: str) -> str:
    """解析密钥引用（env:*；secret:// 未实现 fail-fast）。"""
    from packages.agent_core.model.providers.config import resolve_api_key

    return resolve_api_key(api_key_ref)


def _as_float(value: JsonValue) -> float:
    """向量分量收窄（int/float 直接转；其余形状/非法数值 CONTRACT_MISMATCH fail-closed）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise CoreError.business(
            "CONTRACT_MISMATCH", "embedding component not numeric", repr(value)[:40]
        )
    try:
        return float(value)
    except ValueError as exc:
        raise CoreError.business(
            "CONTRACT_MISMATCH", "embedding component not a number", repr(value)[:40]
        ) from exc


def cosine_similarity(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """本地余弦相似度（零依赖；维度不一致视为不可比，返回 0.0 由级联降级）。"""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    if norm == 0.0:
        return 0.0
    return dot / norm


class VectorEndpoint:
    """共享 HTTP embed 端点访问（/embeddings 直连 + 密钥解析），无状态。"""

    def __init__(self, provider: EmbeddingProvider, *, model_version: str = "") -> None:
        """注入 embedding provider 配置。

        Args:
            provider: embedding_providers 激活条目。
            model_version: 端点模型版本（入遥测与快照绑定，阈值校准用）。
        """
        self._provider = provider
        self._version = model_version or provider.model_id

    @property
    def version(self) -> str:
        """embedding 版本标识（写意图路由遥测与 retrieval_snapshot 绑定）。"""
        return self._version

    def embed_tuple(self, text: str) -> tuple[float, ...]:
        """调真实 /embeddings 端点把文本映射为向量（形状非法 CONTRACT_MISMATCH）。

        维度守卫：返回维度 ≠ 配置 dim 即拒绝（复审 Minor：维度漂移静默落
        余弦=0 降级路径会污染检索/裁定，fail-closed）。
        """
        data = _post_json(
            self._provider.base_url,
            _resolve_key(self._provider.api_key_ref),
            _EMBEDDINGS_PATH,
            {"model": self._provider.model_id, "input": [text]},
        )
        items = data.get("data")
        if not isinstance(items, list) or not items:
            raise CoreError.business(
                "CONTRACT_MISMATCH", "embeddings response missing data", ""
            )
        first = items[0]
        if not isinstance(first, dict):
            raise CoreError.business(
                "CONTRACT_MISMATCH", "embeddings data[0] not object", ""
            )
        vector = first.get("embedding")
        if not isinstance(vector, list):
            raise CoreError.business(
                "CONTRACT_MISMATCH", "embedding not array", ""
            )
        out = tuple(_as_float(x) for x in vector)
        if len(out) != self._provider.dim:
            raise CoreError.business(
                "CONTRACT_MISMATCH",
                f"embedding dim mismatch: got {len(out)}, config {self._provider.dim}",
                self._provider.model_id,
            )
        return out


class HttpCorpusEmbedder(VectorEndpoint):
    """M10 ``EmbeddingPort`` 实现（embed 返回 tuple[float, ...] 契约逐字对齐）。

    M06 L2 语义路由 Embedder 的 guardrails 侧适配见
    ``services/guardrails/gateway_ports.py``（返回 Embedding dataclass）。
    """

    def embed(self, text: str) -> tuple[float, ...]:
        """调真实 /embeddings 端点把文本映射为向量。"""
        return self.embed_tuple(text)

    def similarity(self, a: tuple[float, ...], b: tuple[float, ...]) -> float:
        """余弦相似度（与 embed 同版本，I10）。"""
        return cosine_similarity(a, b)


class HttpReranker:
    """M10 ``RerankPort`` 实现（cross-encoder /rerank 端点）。

    请求 ``{model, query, documents: [text...]}``，响应
    ``{results: [{index, relevance_score}]}``（Jina/Cohere 兼容形状）。
    fail-closed：results 覆盖不全 / 含非 dict 项 → CONTRACT_MISMATCH（复审 M4，
    不静默丢候选）；按 relevance_score 降序重排（top-k 由调用方裁剪）。
    端点失败沿 ``CoreError.infra`` 上抛（调用方降级 RRF 原序）。
    """

    def __init__(self, provider: EmbeddingProvider, *, model_version: str = "") -> None:
        """注入 rerank provider 配置（模型 id 用 ``rerank_model_id``，缺省回落 model_id）。"""
        self._provider = provider
        self._model_id = provider.rerank_model_id or provider.model_id
        self._version = model_version or self._model_id

    @property
    def version(self) -> str:
        """rerank 版本标识（替换 _SNAPSHOT_VERSIONS["rerank"] 占位，C7）。"""
        return self._version

    def rerank(self, query: str, candidates: list[Candidate]) -> list[Candidate]:
        """按 query 对候选重排；端点失败沿 CoreError.infra 上抛（调用方降级 RRF 原序）。"""
        if not candidates:
            return []
        data = _post_json(
            self._provider.base_url,
            _resolve_key(self._provider.api_key_ref),
            _RERANK_PATH,
            {
                "model": self._model_id,
                "query": query,
                "documents": [c.text for c in candidates],
            },
        )
        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(candidates):
            raise CoreError.business(
                "CONTRACT_MISMATCH",
                f"rerank results coverage mismatch: got {len(results) if isinstance(results, list) else 'non-list'}"
                f", expected {len(candidates)}",
                self._model_id,
            )
        scored: list[tuple[float, Candidate]] = []
        for item in results:
            if not isinstance(item, dict):
                raise CoreError.business(
                    "CONTRACT_MISMATCH", "rerank result not object", self._model_id
                )
            index = item.get("index")
            score = item.get("relevance_score")
            if not isinstance(index, int) or not (0 <= index < len(candidates)):
                raise CoreError.business(
                    "CONTRACT_MISMATCH", "rerank result index out of range", str(index)
                )
            base = candidates[index]
            value = float(score) if isinstance(score, (int, float)) else base.score
            scored.append((value, Candidate(
                doc_id=base.doc_id, text=base.text, score=value, source=base.source,
            )))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [cand for _, cand in scored]


class HttpNer:
    """ADR-019 D-1 NER 追加层端口（§9.0b：追加而非替代规则掩码硬门禁）。

    实现 ``services.retriever.ports.NerPort``：POST {base_url}/ner
    ``{"text": ...}`` → ``{"entities": [{label, start, end, text}]}``。
    识别结果必须经 M06 is_valid_pii 真值校验二次确认后才掩码（ADR-019 §4.3，
    由调用方执行）；本类不做校验、不削第一道规则门禁。
    """

    def __init__(self, provider: EmbeddingProvider, *, model_version: str = "") -> None:
        """注入 NER provider 配置（模型 id 用 ``ner_model_id``，缺省回落 model_id）。"""
        self._provider = provider
        self._model_id = provider.ner_model_id or provider.model_id
        self._version = model_version or self._model_id

    @property
    def version(self) -> str:
        """NER 模型版本（写 _SNAPSHOT_VERSIONS["ner"]，ADR-019 §4.4）。"""
        return self._version

    def detect(self, text: str) -> list[JsonObject]:
        """识别 PERSON/LOCATION/ORG 实体，返回 [{label, start, end, text}]。"""
        data = _post_json(
            self._provider.base_url,
            _resolve_key(self._provider.api_key_ref),
            _NER_PATH,
            {"text": text, "model": self._model_id},
        )
        entities = data.get("entities")
        if not isinstance(entities, list):
            raise CoreError.business(
                "CONTRACT_MISMATCH", "ner response missing entities", ""
            )
        out: list[JsonObject] = []
        for item in entities:
            if isinstance(item, dict):
                out.append(cast(JsonObject, item))
        return out


__all__ = [
    "HttpCorpusEmbedder",
    "HttpNer",
    "HttpReranker",
    "VectorEndpoint",
    "cosine_similarity",
]
