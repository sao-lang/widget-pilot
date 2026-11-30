"""ADR-028 目标8（P0 附件澄清协议）：附件角色 sniffing（纯规则，零模型）。

职责：给「用途不明」的附件产出角色先验与置信度，供澄清协议逐附件反问；
CSS/JSON 文本附件**必须**澄清角色（数据源/样式表/配置），不再 mime 静默兜底。
角色值域对齐 contracts.AttachmentRole（data_source/style_reference/config/
ignore + visual_reference/content_extraction）。
"""
from __future__ import annotations

import json
import logging
import re

logger = logging.getLogger(__name__)

__all__ = ["ROLE_OPTIONS", "sniff_text_role", "text_preview"]


ROLE_OPTIONS: tuple[str, ...] = (
    "data_source",
    "style_reference",
    "visual_reference",
    "content_extraction",
    "config",
    "ignore",
)
"""澄清卡给用户的角色选项（确定性顺序）。"""

_CSS_BLOCK_RE = re.compile(r"[.#@a-zA-Z_\u4e00-\u9fff][\w\u4e00-\u9fff-]*\s*\{[^{}]*:[^{}]*\}")
_CSS_PROP_RE = re.compile(r"\b(margin|padding|color|background|font|border|display|width|height)\s*:")


def sniff_text_role(text: str) -> str | None:
    """纯规则 sniffing 文本附件角色：CSS/JSON/配置先验，判不出返回 None。

    CSS 优先（json.loads 也可能吃下 CSS 片段的情况不存在，但 {} 同时满足
    JSON 与 CSS 大括号——CSS 属性模式更特异，先判 CSS 再判 JSON）。
    """
    sample = text[:4096]
    css_hits = len(_CSS_BLOCK_RE.findall(sample))
    if css_hits >= 1 and len(_CSS_PROP_RE.findall(sample)) >= 2:
        return "style_reference"
    stripped = sample.strip()
    if stripped[:1] in ("{", "["):
        try:
            json.loads(stripped)
            return "config"
        except Exception as exc:  # noqa: BLE001 - 非法 JSON 不是配置
            logger.debug("sniff: not valid JSON: %s", exc)
    return None


def text_preview(text: str, limit: int = 200) -> str:
    """澄清卡展示用的文本预览（截断标注，不回传全文）。"""
    body = text.strip()[:limit]
    return body + ("…" if len(text.strip()) > limit else "")
