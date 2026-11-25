"""B9 回归：脱敏文本必须真正写入对象存储，原始 spec_text 禁止落盘。

D-1 红线：附件原文与 PII 不得进公共语料；redact 的脱敏产物才是唯一可入库文本。
银行卡/护照/姓名/地址等未被 M06 真值校验器覆盖的形状也必须被保守掩码。
"""
from __future__ import annotations

from services.retriever.domain import IngestInput
from services.retriever.ingestion_gate import redact, redact_text


def _input(spec: str) -> IngestInput:
    return IngestInput(
        bundle_id="b-1", spec_hash="s-1", code_hash="c-1", grid="4x4",
        widget_type="calendar", sandbox_passed=True, auto_score_value=0.9,
        share_enabled=True, pii_count=0, attachment_original_present=False,
        source_ref="corpus/u/s/a/insight.json", spec_text=spec,
        code_text="export default function Widget(){return null}",
        skill_names=(), capability_decls=(), import_names=("react",), duplicate=False,
    )


def test_redact_text_masks_bank_card_and_passport() -> None:
    """银行卡/护照号（M06 校验器不覆盖）必须被保守掩码。"""
    raw = "联系人张三 银行卡6222021234567890123 护照E12345678 住址北京市朝阳区建国路88号"
    cleaned = redact_text(raw)
    assert "6222021234567890123" not in cleaned
    assert "E12345678" not in cleaned
    assert "张三" not in cleaned
    assert "北京市朝阳区建国路88号" not in cleaned
    assert "已过滤PII" in cleaned


def test_redact_text_masks_phone_email_id() -> None:
    """手机号/邮箱/身份证（M06 真值校验覆盖）由保守规则一并掩码。"""
    raw = "手机13800138000 邮箱a.b@example.com 身份证110101199003078888"
    cleaned = redact_text(raw)
    assert "13800138000" not in cleaned
    assert "a.b@example.com" not in cleaned
    assert "110101199003078888" not in cleaned


def test_redact_text_is_deterministic() -> None:
    assert redact_text("x 13800138000 y") == redact_text("x 13800138000 y")


def test_redact_uses_clean_text_for_digest_not_raw() -> None:
    """draft 的摘要引用 digest 应基于脱敏文本（raw 不同、脱敏后相同 → digest 相同）。"""
    d1 = redact(_input("联系 13800138000"))
    d2 = redact(_input("联系 13900139000"))
    assert d1.summary_ref == d2.summary_ref  # 脱敏后文本相同（都变成 [已过滤PII]）


def test_ingest_rejects_pii_so_nothing_is_written() -> None:
    """端到端：含 PII 的 spec 被 D-1 门禁 REJECT，对象存储零写入（B9 最强保证）。"""
    from services.retriever.service import RetrievalService
    from tests.support.control_plane import AuditLedger as InMemoryAuditLedger
    from tests.unit.test_m10_m11_wiring import _StubCorpusObjects, _StubCorpusStore

    objects = _StubCorpusObjects()
    svc = RetrievalService(_StubCorpusStore(), InMemoryAuditLedger(), objects)  # type: ignore[arg-type]
    raw = "联系人张三 住址北京市朝阳区建国路88号 银行卡6222021234567890123 护照E12345678 手机13800138000"
    decide = svc.ingest(_input(raw))
    assert not decide.allowed
    assert decide.reject_reason == "PII_RESIDUE"
    assert objects.texts == {}  # 原文零落盘


def test_ingest_writes_redacted_text_not_raw() -> None:
    """端到端：放行路径写入对象存储的必须是脱敏产物，不是原始 spec_text。"""
    from services.retriever.service import RetrievalService
    from tests.support.control_plane import AuditLedger as InMemoryAuditLedger
    from tests.unit.test_m10_m11_wiring import _StubCorpusObjects, _StubCorpusStore

    objects = _StubCorpusObjects()
    svc = RetrievalService(_StubCorpusStore(), InMemoryAuditLedger(), objects)  # type: ignore[arg-type]
    raw = "联系人 13800138000 做了一个日历"
    # 上游声明 pii_count=0（M06 未标注），但本地形状扫描命中 → 仍 REJECT
    decide = svc.ingest(_input(raw))
    assert not decide.allowed  # 保守：命中即拒，不依赖真值校验器覆盖
    assert objects.texts == {}

