"""T6 附件澄清协议测试（ADR-028 目标8 / P0）。

覆盖：CSS/JSON 角色澄清、用途不明逐附件反问、显式用途不反问、
确认结果写回、纯规则 sniffing。
"""

from __future__ import annotations

from typing import Any, cast

from services.guardrails.attachment_sniff import sniff_text_role


class _Att:
    def __init__(self, att_id: str, kind: str, mime: str, source_ref: str = "") -> None:
        self.id = att_id
        self.kind = kind
        self.mime = mime
        self.source_ref = source_ref


class _Reader:
    """素材读取替身：按 ref 返回预置文本。"""

    def __init__(self, contents: dict[str, str]) -> None:
        self._contents = contents

    def get(self, ref: str) -> bytes:
        key = ref.split("#")[0]
        return self._contents.get(key, "").encode("utf-8")


CSS = ".card { margin: 0 auto; color: #333; border: 1px solid #eee; }"
JSON_DATA = '[{"date": "2026-11-30", "temp": 12}, {"date": "2026-12-01", "temp": 15}]'


def test_sniff_css_returns_style_role() -> None:
    assert sniff_text_role(CSS) == "style_reference"


def test_sniff_json_returns_config_role() -> None:
    assert sniff_text_role(JSON_DATA) == "config"


def test_sniff_plain_text_returns_none() -> None:
    assert sniff_text_role("今天天气不错，写点散文。") is None


def _run(description: str, attachments: tuple, *, reader: object | None = None,
         clarification_answer: str = "") -> dict[str, Any]:
    from services.deterministic.channel import AssetReader, run_deterministic

    # cast 仅收口静态类型：运行时仍是同一 ChannelResult，断言与行为完全不变。
    return cast(dict[str, Any], run_deterministic(
        description, user_id="u1", session_id="s1",
        attachments=attachments,
        # cast 仅静态满足 AssetReader 端口，运行时还是传入同一个测试替身。
        asset_reader=cast(AssetReader, reader) if reader is not None else None,
        clarification_answer=clarification_answer,
    ))


def test_css_attachment_requires_role_clarification() -> None:
    """CSS 附件未提用途 → attachment_role 反问（不再 mime 静默兜底）。"""
    result = _run(
        "做一个 2x2 天气卡片", (_Att("a1", "text", "text/css", "blob/css1"),),
        reader=_Reader({"blob/css1": CSS}),
    )
    assert result["branch"] == "clarification"
    assert result["question_kind"] == "attachment_role"
    choices = result["target_choices"]
    assert choices and choices[0]["attachment_id"] == "a1"
    assert choices[0]["sniffed_role"] == "style_reference"


def test_json_content_sniffed_as_config() -> None:
    """JSON 内容（mime 泛化 text/*）靠 sniffing 出 config 先验。"""
    result = _run(
        "做一个 2x2 时钟", (_Att("a2", "text", "text/plain", "blob/j1"),),
        reader=_Reader({"blob/j1": JSON_DATA}),
    )
    assert result["question_kind"] == "attachment_role"
    assert result["target_choices"][0]["sniffed_role"] == "config"


def test_explicit_purpose_role_assignment() -> None:
    """显式用途 → 角色带 explicit 来源、不进澄清队列（协议层不反问）。

    （分句用途抽取的规则层局限属 P2 解析升级范畴，这里锁协议判定语义。）
    """
    from services.deterministic.channel import _resolve_attachment_role

    info = _resolve_attachment_role("img1", "image", "image/png", "底图", object(), None, {})
    assert info["role"] == "visual_reference"
    assert info["role_source"] == "explicit_purpose"
    assert info["needs_role_confirm"] is False


def test_confirmed_roles_written_back_no_reask() -> None:
    """确认答复（紧凑格式）→ 角色写回简报，不再反问（确认结果进任务书）。"""
    result = _run(
        "做一个 2x2 天气卡片", (_Att("a1", "text", "text/css", "blob/css1"),),
        reader=_Reader({"blob/css1": CSS}),
        clarification_answer='{"a1": "style_reference"}',
    )
    assert result["branch"] == "prepared"
    ctx = result["interp_context"]
    assert ctx["attachments"][0]["role"] == "style_reference"
    assert ctx["attachments"][0]["role_source"] == "user_confirmed"
    assert ctx["attachments"][0]["role_confidence"] == 1.0


def test_confirmed_roles_compact_format() -> None:
    """紧凑格式 "a1:style_reference" 同样接受（澄清卡点选回传形状）。"""
    result = _run(
        "做一个 2x2 天气卡片", (_Att("a1", "text", "text/css", "blob/css1"),),
        reader=_Reader({"blob/css1": CSS}),
        clarification_answer="a1:style_reference",
    )
    assert result["branch"] == "prepared"
    assert result["interp_context"]["attachments"][0]["role"] == "style_reference"


def test_no_attachments_unaffected() -> None:
    """无附件路径完全不受澄清协议影响（零回归）。"""
    result = _run("做一个 2x2 时钟", ())
    assert result["branch"] == "prepared"
