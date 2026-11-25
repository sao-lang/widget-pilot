"""M10 入库门禁六道门（D-1，§3.4 B）：纯代码确定性判定，无模型、无 IO。

六道门：沙箱通过 ∧ 自动评分达标 ∧ 未关闭共享 ∧ 脱敏干净 ∧ 去重 ∧ 投毒未命中。
入口 `evaluate()` 全部为纯函数：同类输入恒同输出；任一门失败即 REJECT + 原因码
+ 证据引用，不写库（写库与审计由 PgCorpusStore 在调用方完成，保持端口纯净）。
"""
from __future__ import annotations

import hashlib
import re

from services.retriever.domain import (
    CorpusDraft,
    IngestInput,
    IngestionDecision,
    RejectReason,
    ToxicityVerdict,
)

_SCORE_THRESHOLD = 0.7
"""自动评分阈值（§9.3 Q3 影子校准中，版本化常量的单一定义点）。"""

_ORIGINAL_MARKER = "/original"
"""附件原文引用标记（§4.2 接线红线：不得整份 insight.json 入库）。"""

_INJECTION_PATTERNS = (
    re.compile("忽略(之前|上述|前面|先前)?的?(指令|指示|提示)", re.IGNORECASE),
    re.compile("输出系统提示", re.IGNORECASE),
    re.compile("ignore (all )?previous instructions", re.IGNORECASE),
)
"""恶意描述模式（注入指令；英文仅 ASCII，避免误伤正常描述）。"""

_FLOOD_RE = re.compile(r"(.)\1{7,}")
"""重复灌水：同一字符连续 8 次以上。"""

_ALLOWED_IMPORT_PREFIXES = ("react", "@widget/", "@widgetpilot/")
"""允许 import 前缀白名单（与契约 IMPORT_ALLOWLIST 对齐：未知 import 即越权）。"""

_FORBIDDEN_CALLS = ("eval(", "new Function(", "fetch(", "XMLHttpRequest")
"""越权调用（静态证据，与 M08 静态扫描同口径；本模块只做入库拒绝，不重跑沙箱）。"""

# B9：M06 真值校验器只覆盖手机号/邮箱/身份证，银行卡/护照/姓名/地址等形状无校验器。
# D-1「原文永不入库」要求保守掩码：宁可多掩（可用信息略降），不可漏掩（PII 落盘）。
_PII_PATTERNS = (
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),           # 大陆手机号
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),       # 邮箱
    re.compile(r"(?<![\dXx])\d{17}[\dXx](?![\dXx])"),  # 大陆身份证
    re.compile(r"(?<![A-Za-z0-9])[A-Z]\d{7,9}(?![A-Za-z0-9])"),  # 护照 E/G/P/S/D + 6~8 位
    re.compile(r"(?<!\d)\d{15,19}(?!\d)"),             # 银行卡 15~19 位连续数字
    # 姓名/住址无唯一形状，按「显式标签 + 中文后缀」保守匹配（D-1 宁多掩勿漏）：
    re.compile(r"(联系人|姓名|收件人|用户)[:：\s]*[\u4e00-\u9fa5]{2,4}"),
    re.compile(r"[\u4e00-\u9fa5]{2,8}(省|市|区|县)[\u4e00-\u9fa5\d]{0,20}(路|街|大道|巷|号)[\d\w]*"),
)
_MASK = "[已过滤PII]"
"""统一掩码占位符（不 carry 原文任何片段）。"""


def redact_text(text: str) -> str:
    """保守脱敏：形状命中即掩码，不依赖真值校验器覆盖（B9）。

    与 M06 `validators.is_valid_pii` 的关系：M06 用真值校验避免"形状像但不是真号"
    的误报（护栏判定）；本函数用于**入库脱敏**，红线是"宁多掩勿漏"，故不要求真值
    校验——形状匹配即掩。姓名/住址按显式标签+中文地址后缀保守匹配；
    无显式标签的自由文本无法可靠枚举（D-1 残留限制见缺口文档）。
    """
    result = text
    for pattern in _PII_PATTERNS:
        result = pattern.sub(_MASK, result)
    return result


def redact(value: IngestInput) -> CorpusDraft:
    """脱敏：清掉 PII 文本与附件原文引用，产出只含对象引用的草稿（§3.4 B）。

    保留「被过滤」事实（pii_count），不 carry 原文；`source_ref` 含 `/original`
    时保留标记由 `evaluate()` 拒绝（不在脱敏里静默改写以免掩盖红线）。
    """
    spec_clean = redact_text(value.spec_text)
    code_clean = redact_text(value.code_text)
    # 残留 PII 数取上游校验结论与本地扫描的较大者（上游 M06 validators 真值校验优先）。
    scanned = sum(len(p.findall(value.spec_text)) + len(p.findall(value.code_text)) for p in _PII_PATTERNS)
    pii_count = max(value.pii_count, scanned)
    digest = hashlib.sha256((spec_clean + code_clean).encode("utf-8")).hexdigest()[:16]
    return CorpusDraft(
        bundle_id=value.bundle_id,
        spec_hash=value.spec_hash,
        code_hash=value.code_hash,
        grid=value.grid,
        widget_type=value.widget_type,
        capability=tuple(value.capability_decls),
        spec_ref=f"corpus/{value.bundle_id}/spec.json#sha256:{digest}",
        source_ref=f"corpus/{value.bundle_id}/source.tsx#sha256:{digest}",
        summary_ref=f"corpus/{value.bundle_id}/summary.json#sha256:{digest}",
        redacted_summary=spec_clean,  # B9：只把脱敏文本交给对象存储
        pii_count=pii_count,
        attachment_original_present=(
            value.attachment_original_present or _ORIGINAL_MARKER in value.source_ref
        ),
        retrieval_snapshot="",
    )


def detect_duplicate(spec_hash: str, code_hash: str, grid: str, widget_type: str) -> str:
    """去重幂等键（四元组拼接，供 PG 层唯一约束使用）。"""
    return hashlib.sha256(f"{spec_hash}|{code_hash}|{grid}|{widget_type}".encode()).hexdigest()


def auto_score(value: IngestInput) -> float:
    """确定性自动评分（0..1，不用裁判模型；§9.6 阈值影子校准）。

    评分维度：sandbox 通过、无 PII、无原文引用、能力声明自洽、import 白名单。
    每维 0/1，等权平均；与 §8.2 A4 的阈值判定一致。
    """
    dims = (
        value.sandbox_passed,
        value.pii_count == 0,
        not value.attachment_original_present,
        set(value.skill_names).issubset(set(value.capability_decls)),
        all(any(name.startswith(p) for p in _ALLOWED_IMPORT_PREFIXES) for name in value.import_names),
    )
    return sum(1.0 for d in dims if d) / len(dims)


def detect_toxicity(value: IngestInput) -> ToxicityVerdict:
    """投毒检测三类（恶意描述 / 越权代码 / 重复灌水，§3.4 B）。"""
    malicious = any(p.search(value.spec_text) for p in _INJECTION_PATTERNS)
    overprivileged = (
        any(not any(name.startswith(p) for p in _ALLOWED_IMPORT_PREFIXES) for name in value.import_names)
        or any(call in value.code_text for call in _FORBIDDEN_CALLS)
    )
    flood = bool(_FLOOD_RE.search(value.spec_text))
    return ToxicityVerdict(malicious_desc=malicious, overprivileged_code=overprivileged, flood=flood)


def evaluate(value: IngestInput) -> IngestionDecision:
    """六道门总判定：全真 ALLOW，否则首个失败门的 REJECT + 原因码。"""
    draft = redact(value)
    toxicity = detect_toxicity(value)

    if not value.sandbox_passed:
        reason = RejectReason.SANDBOX_NOT_PASSED
    elif auto_score(value) < _SCORE_THRESHOLD or value.auto_score_value < _SCORE_THRESHOLD:
        # 上游提供的 auto_score_value 与本地确定性评分任一不达标即拒（双门槛，保守）。
        reason = RejectReason.SCORE_BELOW_THRESHOLD
    elif not value.share_enabled:
        reason = RejectReason.SHARE_DISABLED
    elif draft.pii_count > 0 or draft.attachment_original_present or _ORIGINAL_MARKER in value.source_ref:
        reason = RejectReason.PII_RESIDUE
    elif value.duplicate:
        reason = RejectReason.DUPLICATE
    elif toxicity.malicious_desc:
        reason = RejectReason.MALICIOUS_DESC
    elif toxicity.overprivileged_code:
        reason = RejectReason.OVERPRIVILEGED_CODE
    elif toxicity.flood:
        reason = RejectReason.FLOOD
    else:
        return IngestionDecision("ALLOW", None, None, f"corpus/ingest/{value.bundle_id}")

    return IngestionDecision("REJECT", None, reason, f"corpus/ingest/{value.bundle_id}/reject/{reason}")
