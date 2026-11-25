"""M10 可注入端口（编码规则 8/9：Protocol + 生产实现，测试桩只在 tests/support）。

purity-exempt-file: 本文件全部为 @runtime_checkable Protocol 接口签名；方法体 `...`
是契约声明非占位，参数已在各方法 docstring 的 Args 段点名说明（同 memory/ports.py 惯例）。

模型端口（C7）：`EmbeddingPort` / `RerankPort` 的真实实现由 M20 Provider 注入；
当前无真实端点/权重时生产构造 fail-fast（不降级 fake），检索走 `degraded=true`
的 BM25+硬过滤路径；测试显式注入 mock（放 tests/support）。
【缺口 M1/M2 · 待 M20】无真实 embedding/rerank 端点；解除条件见
`docs/modules/M10-模型依赖与测试缺口标注.md` §4。禁止在源码内造 fake 向量冒充真实端点。
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from packages.agent_core.types import Candidate
from packages.contracts.types import JsonObject
from services.retriever.domain import (
    CorpusDraft,
    IngestionDecision,
    RetrievalQuery,
)


@runtime_checkable
class EmbeddingPort(Protocol):
    """文本向量化端口（真实端点由 M20 注入；无端点 fail-fast，不造向量）。"""

    def embed(self, text: str) -> tuple[float, ...]:
        """把文本映射为向量。

        Args:
            text: 归一化后的查询/语料文本。

        Returns:
            浮点向量；维度与 rerank 版本一起写入 retrieval_snapshot。
        """
        ...

    def similarity(self, a: tuple[float, ...], b: tuple[float, ...]) -> float:
        """计算两向量相似度（真实端点须与 embed 同版本）。"""
        ...


@runtime_checkable
class RerankPort(Protocol):
    """top-k 重排端口（真实 cross-encoder 由 M20 注入；无端点降级 RRF 原序）。"""

    def rerank(self, query: str, candidates: list[Candidate]) -> list[Candidate]:
        """按 query 重排候选。

        Args:
            query: 归一化查询。
            candidates: RRF 融合后的候选列表。

        Returns:
            重排后的候选（top-k 由调用方裁剪）。
        """
        ...


@runtime_checkable
class CorpusObjectPort(Protocol):
    """语料脱敏对象读写端口（生产 S3 兼容存储；测试桩在 tests/support）。

    大对象外置：入库时写脱敏摘要，检索时读回真实片段文本（不把正文塞进 PG）。
    """

    def put_summary(self, bundle_id: str, text: str) -> str:
        """写脱敏摘要文本，返回带 hash 的对象引用。"""
        ...

    def get_summary(self, ref: str) -> str:
        """按引用读回脱敏摘要文本（读时校验 hash，篡改即抛）。"""
        ...


@runtime_checkable
class CorpusStorePort(Protocol):
    """语料持久化端口（生产 PgCorpusStore）。"""

    def upsert(self, draft: CorpusDraft, decision: IngestionDecision) -> str:
        """写入一条 ACTIVE 语料（幂等键 bundle_id+spec_hash），返回 corpus_id。"""
        ...

    def revoke(self, corpus_ids: list[str]) -> int:
        """按 id 批量撤回（revoked_at=now()），返回实际变更条数（幂等）。"""
        ...

    def revoke_by_bundle(self, bundle_id: str) -> int:
        """按 bundle_id 撤回（M09 删除事件接线点），返回实际变更条数。"""
        ...

    def candidates(self, query: RetrievalQuery) -> list[Candidate]:
        """SQL 硬过滤后返回候选（先于任何语义召回，I6）。"""
        ...


@runtime_checkable
class RetrievalPort(Protocol):
    """M07 上下文第 3 槽检索端口（与 memory/ports.py::RetrievalPort 鸭子兼容）。"""

    def retrieve(self, query: str, top_k: int) -> list[Candidate]:
        """按查询返回候选；无结果返回空列表（不编造，转 notice）。"""
        ...


@runtime_checkable
class NerPort(Protocol):
    """ADR-019 D-1 NER 追加层端口（真实实现由 M20 Provider 注入）。

    追加层语义：在 ``redact_text()`` 7 段规则掩码 + 命中即 REJECT 之后工作，
    只处理「已过规则」文本；识别结果必须经 M06 ``is_valid_pii`` 真值校验二次
    确认后才掩码（ADR-019 §4.3）。无端点时不构造（fail-fast 语义由装配层承担），
    禁 fake；测试 mock 放 tests/support（同 EmbeddingPort/RerankPort 纪律）。
    当前状态：端口已定义，端点未接入（Open），见 M20 缺口文档。
    """

    def detect(self, text: str) -> list[JsonObject]:
        """识别 PERSON/LOCATION/ORG 实体。

        Args:
            text: 已过规则掩码的候选文本。

        Returns:
            实体列表（[{label, start, end, text}]，JsonObject 单一不确定结构）。
        """
        ...


@runtime_checkable
class EvalReportSinkPort(Protocol):
    """M11 指标数据源（C5：M10 只提供数据源，不注册 /api/metrics 路由）。"""

    def push_eval_report(self, report_ref: str, metrics: dict[str, float]) -> None:
        """把评测报告指标推给 M11 采集面。
        
        Args:
            report_ref: 对象存储报告引用。
            metrics: 主/配套指标的数值字典（分布与置信区间由报告体承载）。
        """
        ...
