"""2026-11-27 附件域审计修复的单测：文本摘录 / 风格主色 / L0 brief 同步。"""

from __future__ import annotations

import io

from services.control_plane.attachments.processor_adapter import RealProcessor
from services.control_plane.attachments.real_processors import (
    process_style,
    process_text_extract,
)


def _png_bytes() -> bytes:
    from PIL import Image

    # 三竖条多色图，保证量化后至少 3 个主色桶
    img = Image.new("RGB", (96, 32))
    for x_start, color in (
        (0, (200, 30, 40)),
        (32, (30, 200, 60)),
        (64, (40, 60, 220)),
    ):
        for x in range(x_start, x_start + 32):
            for y in range(32):
                img.putpixel((x, y), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_text_extract_processor_returns_text() -> None:
    result = process_text_extract("第一行\n第二行".encode())
    assert result.handler == "TextExtractProcessor"
    assert result.extracted["line_count"] == 2
    assert result.extracted["truncated"] is False
    assert result.insight_quality == 1.0


def test_text_extract_truncates_long_text() -> None:
    from services.control_plane.attachments.constants import MAX_TEXT_OUT

    data = ("a" * (MAX_TEXT_OUT + 10)).encode("utf-8")
    result = process_text_extract(data)
    assert result.extracted["truncated"] is True
    assert len(str(result.extracted["text"])) == MAX_TEXT_OUT


def test_text_extract_rejects_non_utf8() -> None:
    import pytest

    with pytest.raises(ValueError):
        process_text_extract(b"\xff\xfe\x00binary")


def test_style_processor_extracts_palette() -> None:
    result = process_style(_png_bytes())
    assert result.handler == "StyleRefProcessor"
    palette = result.extracted["palette"]
    assert isinstance(palette, list) and len(palette) == 3
    assert result.insight_quality == 1.0


def test_style_processor_rejects_pixel_bomb() -> None:
    import pytest
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (5000, 5000)).save(buf, format="PNG")
    with pytest.raises(ValueError):
        process_style(buf.getvalue())


def test_adapter_text_content_extraction_uses_text_extract() -> None:
    result = RealProcessor().process(
        "正文".encode(), "content_extraction", "text", "ref"
    )
    assert result.handler == "TextExtractProcessor"


def test_adapter_image_style_reference_extracts_palette() -> None:
    result = RealProcessor().process(_png_bytes(), "style_reference", "image", "ref")
    assert result.handler == "StyleRefProcessor"
    palette = result.extracted["palette"]
    assert isinstance(palette, list) and len(palette) == 3


def test_code_execute_brief_matches_isolation() -> None:
    from packages.agent_core.tools.registry import REGISTRY

    spec = REGISTRY.get("tool.code.execute")
    if spec is None:
        return  # 该环境未注册 code exec 时跳过（与 test_m08 一致的宽松口径）
    assert "无沙箱隔离" not in spec.brief
    assert "network=none" in spec.brief
