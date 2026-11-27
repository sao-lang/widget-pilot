"""ADR-023 D 阶段设备影响检测真沙箱集成测试（podman 后端）。

真容器跑三类 widget：好 widget 全过（含 7 个 device_impact cases）、
忙循环 widget（3s spin）被 device_impact_cpu_budget 拦下、无限死循环 widget
被 worker 软 deadline 结构化拦截（而非 15s 硬超时降级为基础设施失败）。

前置：wp-sandbox:dev 镜像需包含 D 阶段 runner（2026-11-27 重建）。
跑法：
  WIDGETPILOT_CONTAINER_CLI_PATH=D:/apps/podman/podman.exe pytest -q \
    tests/integration/test_device_impact_podman.py
"""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from services.guardrails.output_ports import SandboxResult
from services.sandbox_runner import container_cli
from services.sandbox_runner.ports import DockerCliRunner
from tests.support.m08 import MemoryEvidenceStore

pytestmark = pytest.mark.skipif(
    not container_cli.available() or not os.getenv("WIDGETPILOT_CONTAINER_CLI_PATH"),
    reason="容器后端不可用（需 WIDGETPILOT_CONTAINER_CLI_PATH 指向 podman）",
)

_LIMITS = {"sandbox_hard_timeout_ms": 15000, "render_timeout_ms": 5000}

_GOOD_TSX = """
import React, { useEffect, useState } from 'react';

export default function Widget() {
  const [count, setCount] = useState(0);
  useEffect(() => {
    const id = setInterval(() => setCount((c) => c + 1), 1000);
    return () => clearInterval(id);
  }, []);
  return <div style={{ width: 150, height: 80 }}>tick {count}</div>;
}
"""

_BUSY_TSX = """
import React from 'react';

export default function Widget() {
  const start = Date.now();
  while (Date.now() - start < 3000) {
    // 忙循环：3s 同步自旋（超出挂载 wall 预算，但可返回）
  }
  return <div style={{ width: 150, height: 80 }}>busy</div>;
}
"""

_HANG_TSX = """
import React from 'react';

export default function Widget() {
  while (true) {
    // 无限死循环：永不返回，验证 worker 软 deadline 结构化拦截
  }
  return <div>never</div>;
}
"""


def _ref(source: str) -> str:
    return "code/it-impact/widget.tsx#sha256:" + hashlib.sha256(source.encode()).hexdigest()


class _MemSource:
    """按 ref 返回 TSX 字节（绕过 S3，专注容器门禁）。"""

    def __init__(self, key: str, tsx: str) -> None:
        self._key = key
        self._tsx = tsx.encode("utf-8")

    def get(self, ref: str) -> bytes:
        key, _, _ = ref.partition("#sha256:")
        assert key == self._key
        return self._tsx


def _run_sandbox(tsx: str, run_id: str) -> SandboxResult:
    from services.sandbox_runner.entry import run_sandbox

    ref = _ref(tsx)
    return run_sandbox(
        run_id=run_id,
        source_ref=ref,
        manifest={"grid": "2x2", "capabilities": []},
        limits=_LIMITS,
        source_store=_MemSource(ref.partition("#sha256:")[0], tsx),
        evidence_store=MemoryEvidenceStore(),
        docker_runner=DockerCliRunner(),
        prefix=f"evidence/it-impact/{run_id}",
    )


def test_good_widget_passes_all_device_impact_cases() -> None:
    """好 widget（1 个 1s interval）真容器全过，含 7 个 device_impact cases。"""
    result = _run_sandbox(_GOOD_TSX, "it-impact-good")
    assert result.passed is True, f"好 widget 未过：{result.reason_code} logs={result.log_ref}"
    names = {c.name: c.passed for c in result.cases}
    for name in (
        "compile",
        "render",
        "size_assert",
        "runtime_no_error",
        "capability_via_bridge",
        "device_api_safe",
        "device_impact_white_screen",
        "device_impact_layout_overflow",
        "device_impact_render_depth",
        "device_impact_timer_density",
        "device_impact_cpu_budget",
        "device_impact_listener_leak",
        "device_impact_device_api_frequency",
    ):
        assert names.get(name) is True, f"case 未过：{name}"


def test_busy_loop_widget_blocked_by_cpu_budget() -> None:
    """忙循环 widget（3s 自旋）被 device_impact_cpu_budget 拦下。"""
    result = _run_sandbox(_BUSY_TSX, "it-impact-busy")
    assert result.passed is False
    assert result.reason_code is not None
    assert result.reason_code.value == "SANDBOX_TEST_FAILED"
    names = {c.name: c.passed for c in result.cases}
    assert names.get("device_impact_cpu_budget") is False


def test_infinite_loop_widget_blocked_by_worker_deadline() -> None:
    """无限死循环 widget：worker 软 deadline 结构化拦截，非 SANDBOX_UNAVAILABLE。"""
    result = _run_sandbox(_HANG_TSX, "it-impact-hang")
    assert result.passed is False
    # 关键：不是基础设施降级（SANDBOX_UNAVAILABLE），而是结构化 widget 失败
    assert result.reason_code is not None
    assert result.reason_code.value == "SANDBOX_TEST_FAILED"
    names = {c.name: c.passed for c in result.cases}
    assert names.get("device_impact_cpu_budget") is False


def _dump_evidence_summary(result: SandboxResult) -> str:  # pragma: no cover - 手动取证辅助
    names = {c.name: c.passed for c in result.cases}
    reason = result.reason_code.value if result.reason_code else None
    return json.dumps({"passed": result.passed, "reason": reason, "cases": names}, ensure_ascii=False)
