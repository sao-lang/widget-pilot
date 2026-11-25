"""M10 知识检索与评测域的数据契约（§6.2，v1.4）。

纯数据定义：dataclass 冻结 + 具名枚举常量，无 IO、无框架、无测试桩。
字段口径对齐设计文档 §6.2；`AttachmentInsight.insight_quality` 按 M05 v1.7 S1
正名（C1），`AgentEventKind` 以 packages/contracts 单一事实来源为准（C2）。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IngestInput:
    """入库门禁的不可信输入（§1.4 / §3.4 B 六道门）。

    Attributes:
        bundle_id: 来源产物标识（幂等键之一）。
        spec_hash / code_hash: 去重四元组的两维。
        grid / widget_type: 硬过滤维度 + 去重维度。
        sandbox_passed: M08 沙箱结论（本模块不重跑，只消费）。
        auto_score_value: 自动评分（确定性规则产出，0..1）。
        share_enabled: 用户未关闭共享（D-1）。
        pii_count: 脱敏后残留 PII 数（须为 0）。
        attachment_original_present: 是否含附件原文引用（须为 False）。
        source_ref: 洞察引用；含 `/original` 即拒（D-1 红线）。
        spec_text / code_text: 待检测文本（恶意描述 / 越权代码）。
        skill_names: 代码声明使用的规程名。
        capability_decls: manifest 声明的能力白名单。
        import_names: 代码的 import 列表（越权检测）。
        duplicate: 上游去重判据结果（PG 层按四元组判定）。
    """

    bundle_id: str
    spec_hash: str
    code_hash: str
    grid: str
    widget_type: str
    sandbox_passed: bool
    auto_score_value: float
    share_enabled: bool
    pii_count: int
    attachment_original_present: bool
    source_ref: str
    spec_text: str
    code_text: str
    skill_names: tuple[str, ...]
    capability_decls: tuple[str, ...]
    import_names: tuple[str, ...]
    duplicate: bool


@dataclass(frozen=True, slots=True)
class CorpusDraft:
    """脱敏后的语料草稿（只含对象引用，不含 PII 原文）。"""

    bundle_id: str
    spec_hash: str
    code_hash: str
    grid: str
    widget_type: str
    capability: tuple[str, ...]
    spec_ref: str
    source_ref: str
    summary_ref: str
    redacted_summary: str  # B9：入库对象写入的唯一文本（脱敏产物，原文禁止落盘）
    pii_count: int
    attachment_original_present: bool
    retrieval_snapshot: str


@dataclass(frozen=True, slots=True)
class ToxicityVerdict:
    """投毒检测结论（三类全假才放行）。"""

    malicious_desc: bool
    overprivileged_code: bool
    flood: bool


@dataclass(frozen=True, slots=True)
class IngestionDecision:
    """入库决策（D-1 六门全通过才 ALLOW）。"""

    kind: str  # ALLOW | REJECT
    corpus_id: str | None
    reject_reason: str | None
    evidence_ref: str

    @property
    def allowed(self) -> bool:
        """是否放行入库。"""
        return self.kind == "ALLOW"


@dataclass(frozen=True, slots=True)
class RetrievalQuery:
    """检索请求（§4.3，硬过滤维度 + spec/recipe 版本 + 预算）。"""

    grid: str
    widget_type: str
    capability: tuple[str, ...]
    spec_hash: str
    recipe_version: str
    intent: str
    token_budget: int


@dataclass(frozen=True, slots=True)
class Citation:
    """可解释引用（§6.2，每个注入片段可溯源）。"""

    corpus_id: str
    bundle_id: str
    grid: str
    recipe_version: str
    chunk_ref: str


@dataclass(frozen=True, slots=True)
class RetrievalChunk:
    """注入片段（不可信数据标注由 M07 slots 层完成）。"""

    chunk_ref: str
    text: str
    token_count: int


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """检索结果（§6.2）。"""

    chunks: tuple[RetrievalChunk, ...]
    retrieval_snapshot: str
    citations: tuple[Citation, ...]
    empty: bool
    degraded: bool
    cache_hit: bool = False


@dataclass(frozen=True, slots=True)
class EvalRunSummary:
    """离线评测运行摘要（§6.1 EvalRun）。"""

    eval_run_id: str
    dataset_kind: str
    times: int
    verdict: str
    report_ref: str


class RejectReason:
    """入库拒绝原因码常量（§5.1 IngestRejectReason）。"""

    SANDBOX_NOT_PASSED = "SANDBOX_NOT_PASSED"
    SCORE_BELOW_THRESHOLD = "SCORE_BELOW_THRESHOLD"
    SHARE_DISABLED = "SHARE_DISABLED"
    PII_RESIDUE = "PII_RESIDUE"
    DUPLICATE = "DUPLICATE"
    MALICIOUS_DESC = "MALICIOUS_DESC"
    OVERPRIVILEGED_CODE = "OVERPRIVILEGED_CODE"
    FLOOD = "FLOOD"
