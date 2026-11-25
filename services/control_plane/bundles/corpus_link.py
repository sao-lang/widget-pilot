"""M09 → M10 语料联动的生产桥接（D-1：用户删除控件 → 公共语料立即失效）。

2026-11-25（会话 2c6ac201）：M10 撤回执行体已落地，新增 `M10CorpusLink` 真实接线——
删除事件直接调 `RetrievalService.revoke_by_bundle`（PG 撤回即时生效）+ 审计留证。
保留 `AuditBackedCorpusLink` 供未注入 M10 的装配点（审计留证不丢），但生产
control_plane 已切到 `M10CorpusLink`（见 api/main.py）；不再把"只写审计"冒充撤回。
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from services.control_plane.audit.ledger import AuditLedgerPort
from services.control_plane.bundles.ports import CorpusLinkPort

_ACTION_CORPUS_INVALIDATE = "bundle_corpus_invalidate"
"""语料失效联动审计动作（M10 消费锚点）。"""


@runtime_checkable
class CorpusRevocationPort(Protocol):
    """M10 语料撤回端口（生产 RetrievalService；测试桩在 tests/support）。"""

    def revoke_by_bundle(self, bundle_id: str, actor: str, reason: str) -> int:
        """按 bundle_id 撤回，返回实际变更条数（幂等）。"""
        ...


class AuditBackedCorpusLink:
    """生产语料联动：删除事件写只追加审计，供 M10 撤回消费（无内存态）。"""

    def __init__(self, audit: AuditLedgerPort) -> None:
        """注入真实审计账本（生产 PgAuditLedger）。"""
        self._audit = audit

    def on_bundle_deleted(self, bundle_id: str, actor: str = "system") -> None:
        """记录一次语料失效请求（不带 PII / 代码，只带 bundle_id + actor）。"""
        self._audit.append(
            actor,
            "",
            _ACTION_CORPUS_INVALIDATE,
            bundle_id,
            {"bundle_id": bundle_id},
            "",
        )


class M10CorpusLink:
    """M09 → M10 真实联动：删除即调 M10 撤回（PG 生效）+ 只追加审计。"""

    def __init__(self, retrieval: CorpusRevocationPort, audit: AuditLedgerPort) -> None:
        """注入 M10 RetrievalService 与 M04 审计账本（生产均 PG）。"""
        self._retrieval = retrieval
        self._audit = audit

    def on_bundle_deleted(self, bundle_id: str, actor: str = "system") -> None:
        """真撤回 + 审计留证（D-1 删除即失效；失败 fail-closed 上抛）。"""
        count = self._retrieval.revoke_by_bundle(bundle_id, actor, "bundle_deleted")
        self._audit.append(
            actor, "", _ACTION_CORPUS_INVALIDATE, "ALLOW",
            {"bundle_id": bundle_id, "affected": count}, "",
        )


def make_corpus_link(audit: AuditLedgerPort) -> CorpusLinkPort:
    """兼容工厂：未注入 M10 时使用审计留证桥（生产改用 M10CorpusLink）。"""
    return AuditBackedCorpusLink(audit)


def make_m10_corpus_link(
    retrieval: CorpusRevocationPort, audit: AuditLedgerPort
) -> CorpusLinkPort:
    """生产工厂：构造 M10 真实撤回联动（缺端口由调用方 fail-fast）。"""
    if retrieval is None or audit is None:
        raise RuntimeError("M09→M10 联动缺少关键端口（retrieval/audit）")
    return M10CorpusLink(retrieval, audit)
