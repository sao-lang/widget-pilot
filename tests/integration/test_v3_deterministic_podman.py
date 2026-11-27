"""主 LLM 产物物化真沙箱集成测试（podman 后端，ADR-021 / ADR-024 v2）。

v2 架构下生成统一交主 LLM，确定性编译器已下线；「真门禁」环节由
llm_artifact 物化管线承担：模型 DONE 信封的 TSX → build_minimal_llm_spec →
真 validate_and_test（输出护栏 + manifest 契约 + 真容器沙箱）→ 真成包。
无容器后端时 skip（环境非回归）；不依赖 S3（内存 stores 注入）。

跑法：
  WIDGETPILOT_CONTAINER_CLI_PATH=D:/apps/podman/podman.exe pytest -q \
    tests/integration/test_v3_deterministic_podman.py
"""
from __future__ import annotations

import os

import pytest

from services.sandbox_runner import container_cli
from services.sandbox_runner.ports import DockerCliRunner
from tests.support.m08 import MemoryEvidenceStore

pytestmark = pytest.mark.skipif(
    not container_cli.available() or not os.getenv("WIDGETPILOT_CONTAINER_CLI_PATH"),
    reason="容器后端不可用（需 WIDGETPILOT_CONTAINER_CLI_PATH 指向 podman）",
)

# 主 LLM 信封形态的合法 TSX（静态数据，无 bridge 调用——能力声明与调用一致）。
_LLM_TSX = (
    'import React from "react";\n'
    "export default function Widget(props) {\n"
    "  const items = Array.isArray(props.data) ? props.data : [];\n"
    "  return (\n"
    '    <div style={{width: "100%", height: "100%"}}>\n'
    "      <span>任务清单</span>\n"
    "      {items.map((it, i) => <div key={i}>{String(it)}</div>)}\n"
    "    </div>\n"
    "  );\n"
    "}\n"
)


class _MemSource:
    """按 key 返回 TSX 字节（绕过 S3，专注验证容器门禁）。"""

    def __init__(self, key: str, tsx: str) -> None:
        self._key = key
        self._tsx = tsx.encode("utf-8")

    def put(self, key: str, payload: bytes) -> None:
        assert key == self._key

    def get(self, ref: str) -> bytes:
        key, _, _ = ref.partition("#sha256:")
        assert key == self._key
        return self._tsx


def test_llm_tsx_passes_real_podman_gates() -> None:
    """主 LLM TSX 真过 podman 三门禁（编译/渲染/尺寸/运行时/能力/交互/设备）。"""
    from services.control_plane.bundles.adapter import is_validation_passed
    from services.deterministic.spec_contract import build_manifest
    from services.orchestrator.llm_artifact import build_minimal_llm_spec
    from services.sandbox_runner.entry import validate_and_test

    spec = build_minimal_llm_spec("主屏幕放一个 4x2 的任务清单，显示待办", "4x2", _LLM_TSX)
    key = "code/it/llm/widget.tsx"
    manifest = build_manifest(spec, recipe_id="llm-primary")
    manifest["model"] = "llm-primary"

    validation = validate_and_test(
        spec,
        key,
        manifest,
        0,
        session_id="it-llm",
        run_id="it-llm-run",
        evidence_store=MemoryEvidenceStore(),
        source_store=_MemSource(key, _LLM_TSX),
        docker_runner=DockerCliRunner(),
        prefix="evidence/it-llm/it-llm-run",
    )
    assert validation.passed is True, f"真门禁未过：{validation.reason_code}"
    assert is_validation_passed(validation) is True
    cases = {c.name: c.passed for c in (validation.sandbox_test.cases if validation.sandbox_test else ())}
    for name in ("compile", "render", "size_assert", "runtime_no_error",
                 "capability_via_bridge", "device_api_safe"):
        assert cases.get(name) is True, f"沙箱 case 未过：{name}"
