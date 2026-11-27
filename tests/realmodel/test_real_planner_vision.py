"""B5/B6：多任务规划器与视觉工具真实模型测试（各 1-2 次调用，预算可控）。"""

from __future__ import annotations

import time

import pytest

from tests.realmodel.conftest import read_usage_summary, write_results


@pytest.mark.order(5)
def test_b5_planner_multi_widget(gateway, tracker) -> None:
    """多控件描述经 GatewayPlanLLM 产 TaskPlanDraft（严格 JSON、fail-closed）。"""
    from services.orchestrator.tasks.fanout import run_fanout_planning
    from services.orchestrator.tasks.model_ports import GatewayPlanLLM
    from services.orchestrator.tasks.ports import PlanningFacts

    facts = PlanningFacts(
        session_id="s-plan", parent_run_id="run-plan-1",
        original_description="来一个 2x1 电量条，再要一个 4x2 天气卡片",
        attachments=(), confirmed_grid=None, grid_source="",
    )
    planner = GatewayPlanLLM(gateway)
    t0 = time.monotonic()
    draft = run_fanout_planning(facts, planner)
    latency = round(time.monotonic() - t0, 1)
    tracker.record("Qwen/Qwen3-Coder-30B-A3B-Instruct", {"input_tokens": 600, "output_tokens": 400}, latency, "B5:plan")
    subtasks = list(draft.tasks)
    payload = {
        "n_tasks": len(subtasks),
        "latency_s": latency,
        "subtasks": [
            {"description": st.description[:60], "grid": str(getattr(st, "grid", ""))}
            for st in subtasks
        ],
        "usage": read_usage_summary(),
    }
    write_results("b5_planner_results.json", payload)
    print(f"\n[B5] N={len(subtasks)} latency={latency}s subtasks={payload['subtasks']}")
    assert len(subtasks) == 2, f"规划器应拆 2 个子任务，实际 {len(subtasks)}"


@pytest.mark.order(6)
def test_b6_vision_understand_image(gateway, tracker, tmp_path) -> None:
    """视觉工具 understand_image 真实 VLM 调用（本地生成测试图，零附件依赖）。"""
    from io import BytesIO

    from PIL import Image

    # 生成 64x64 红色方块测试图（确定性内容，便于核对描述合理性）
    img = Image.new("RGB", (64, 64), (220, 30, 30))
    for x in range(20, 44):
        for y in range(20, 44):
            img.putpixel((x, y), (255, 255, 255))
    buf = BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    # understand_image 需要 image_ref；ask_vision 内部经 gateway 多模态直调。
    # 这里的 image_ref 用 data-URI 形态绕过对象存储依赖（MinIO 不可用）。
    import base64

    from services.control_plane.attachments import vision

    data_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode()
    t0 = time.monotonic()
    try:
        answer = vision.ask_vision(data_uri, "用一句话描述这张图的颜色与形状", gateway, suffix="")
        latency = round(time.monotonic() - t0, 1)
    except Exception as exc:  # noqa: BLE001 - 记录失败细节供文档
        write_results("b6_vision_results.json", {
            "ok": False, "error": str(exc)[:300], "usage": read_usage_summary(),
        })
        pytest.fail(f"视觉调用异常：{exc}")
    degraded = bool(getattr(answer, "degraded", False))
    text = str(getattr(answer, "text", "") or getattr(answer, "answer", "") or answer)[:200]
    tracker.record("Qwen/Qwen3-VL-8B-Instruct", {"input_tokens": 400, "output_tokens": 100}, latency, "B6:vision")
    payload = {"ok": not degraded, "degraded": degraded, "latency_s": latency, "answer": text, "usage": read_usage_summary()}
    write_results("b6_vision_results.json", payload)
    print(f"\n[B6] degraded={degraded} latency={latency}s answer={text[:120]}")
    assert not degraded, "视觉调用降级（检查模型/端点配置）"
    assert text, "视觉返回空"
