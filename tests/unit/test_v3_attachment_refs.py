"""P0 附件生成侧：attachment id → 富对象（工具链可执行）。"""
from __future__ import annotations

from typing import cast

from packages.agent_core.types import JsonObject
from services.control_plane.attachments.stores import AttachmentRow
from services.orchestrator.attachment_refs import resolve_attachments


class _Store:
    def __init__(self, rows: dict[str, AttachmentRow]) -> None:
        self._rows = rows

    def get(self, attachment_id: str) -> AttachmentRow | None:
        return self._rows.get(attachment_id)


def _row(aid: str, *, key: str = "att/u1/s/original.mp4", digest: str = "a" * 64) -> AttachmentRow:
    return AttachmentRow(
        id=aid, user_id="u1", session_id="s1", kind="video", mime="video/mp4",
        size=100, object_key=key, hash=digest,
    )


def test_resolve_attachments_builds_source_ref() -> None:
    """带 hash 的 source_ref 从 store 行拼出（工具链真可执行）。"""
    store = _Store({"a1": _row("a1")})
    resolved = resolve_attachments(["a1"], store)
    assert len(resolved) == 1
    assert resolved[0].id == "a1"
    assert resolved[0].source_ref == "att/u1/s/original.mp4#sha256:" + "a" * 64
    assert resolved[0].kind == "video"


def test_resolve_attachments_skips_missing() -> None:
    """查不到的 id 跳过（不造假绿），不阻断其他附件。"""
    store = _Store({"a1": _row("a1")})
    resolved = resolve_attachments(["missing", "a1"], store)
    assert [item.id for item in resolved] == ["a1"]


def test_image_assets_from_resolved_attachments_feed_interp_context() -> None:
    """resolve_attachments 产出的富对象 → 信息准备通道图片素材（占位符协议）。"""
    from dataclasses import dataclass

    from services.deterministic.channel import (
        collect_image_assets,
        render_interp_context,
    )

    @dataclass(frozen=True)
    class _Att:
        id: str
        kind: str
        mime: str
        source_ref: str

    _PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20  # 小图

    class _Reader:
        def get(self, ref: str) -> bytes:
            assert ref.startswith("att/u1/s/")
            return _PNG

    att = _Att("a1", "image", "image/png", f"att/u1/s/pic.png#sha256:{'a' * 64}")
    assets = collect_image_assets((att,), None, _Reader())
    assert "a1" in assets
    assert assets["a1"].startswith("data:image/png;base64,")
    text = render_interp_context(cast(JsonObject, {
        "task_type": "generate", "intent_id": "", "instances": [],
        "requirements": [],
        "attachments": [{"id": "a1", "kind": "image", "mime": "image/png",
                         "purpose": "底图", "outputs": [],
                         "placeholder": "{{IMG:a1}}"}],
        "image_assets": assets, "capabilities_hint": [], "target": None,
    }))
    assert "{{IMG:a1}}" in text


def test_image_assets_skip_oversize_and_non_image() -> None:
    """超大图与非图片附件不进素材表（诚实降级，不炸 prompt/sink）。"""
    from dataclasses import dataclass

    from services.deterministic.channel import collect_image_assets

    @dataclass(frozen=True)
    class _Att:
        id: str
        kind: str
        mime: str
        source_ref: str

    class _Reader:
        def __init__(self, blobs: dict[str, bytes]) -> None:
            self.blobs = blobs

        def get(self, ref: str) -> bytes:
            return self.blobs[ref.partition("#sha256:")[0]]

    big = _Att("big", "image", "image/png", f"att/u1/s/big.png#sha256:{'b' * 64}")
    csv_att = _Att("data", "text", "text/csv", f"att/u1/s/rows.csv#sha256:{'c' * 64}")
    assets = collect_image_assets(
        (big, csv_att), None,
        _Reader({"att/u1/s/big.png": b"x" * 200_000}),
    )
    assert assets == {}
