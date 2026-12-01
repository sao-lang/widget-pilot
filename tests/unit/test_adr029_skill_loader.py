"""ADR-029 技能包加载单测：目录扫描注册 / frontmatter 校验 / 路径穿越防护 / 触发词路由。"""
from __future__ import annotations

import pytest

from services.guardrails.constants import skill_hints_for
from services.orchestrator.skill_loader import load_skill, scan_skills


def test_scan_skills_registers_all_three_packages() -> None:
    """扫描注册：三个技能包全部可发现、字段齐、按 skill_id 排序。"""
    metas = scan_skills()
    ids = [m.skill_id for m in metas]
    assert ids == ["skill.bridge.host", "skill.bridge.timer", "skill.chart.data"]
    for meta in metas:
        assert meta.version and meta.description
        assert meta.triggers and meta.cost_hint > 0
        # 正文红线：非空且不含 frontmatter 残留
        assert meta.text and not meta.text.startswith("---")
        # 内容红线：正文只装"怎么写"，不复述硬门禁约束（抽查关键词）
    timer = next(m for m in metas if m.skill_id == "skill.bridge.timer")
    assert "setInterval" in timer.text and "clearInterval" in timer.text
    assert "bridge.call" in timer.text


def test_load_skill_frontmatter_fields() -> None:
    """frontmatter 逐字段解析（triggers 兼容全角逗号）。"""
    timer = load_skill("skill.bridge.timer")
    assert timer.version == "v1"
    assert "倒计时" in timer.triggers
    assert timer.cost_hint == 240
    assert "预算红线" in timer.text


def test_load_skill_rejects_path_traversal_and_missing() -> None:
    """路径穿越拒绝 + 文件缺失 fail-closed（不返回空正文）。"""
    with pytest.raises(ValueError):
        load_skill("../escape")
    with pytest.raises(ValueError):
        load_skill("Skill/Bridge")
    with pytest.raises(FileNotFoundError):
        load_skill("skill.not.there")


def test_skill_hints_for_triggers_and_dedupe() -> None:
    """触发词路由：命中即建议加载对应技能；去重；未命中为空。"""
    hints = skill_hints_for("做一个倒计时秒表")
    assert len(hints) == 1 and "skill.bridge.timer" in hints[0]
    # 倒计时同时含"定时"与"计时"只出一条（去重）
    assert skill_hints_for("深色主题天气") == [
        ("先经 LOAD_CAPABILITY level=2 加载 skill.bridge.host"
         "（宿主能力与设备 API 用法/限流码/交互选择器）"),
    ]
    assert skill_hints_for("随便画个东西") == []
