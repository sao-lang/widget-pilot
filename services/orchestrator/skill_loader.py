"""ADR-029 技能包加载（packages/skills/<skill_id>/SKILL.md）。

目录扫描自动注册：加技能 = 加目录，零代码改动。frontmatter 声明
skill_id/version/description/triggers/cost_hint，正文为操作指南
（API 契约/可照抄代码模式/常见坑——只装硬门禁覆盖不了的知识）。
skill_id 白名单字符校验（防路径穿越）；SKILL.md 缺失或 frontmatter
缺 description → 启动期 fail-closed（不静默跳过、不编造正文）。
本模块只读索引与加载，不编写技能正文。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9.]*$")
"""skill_id 合法字符：小写字母/数字/点；拒绝斜杠与上级路径。"""


def _skills_dir() -> Path:
    """技能库根目录（相对项目根，测试与生产同路径）。"""
    return Path(__file__).resolve().parents[2] / "packages" / "skills"


@dataclass(slots=True, frozen=True)
class SkillMeta:
    """技能元数据（frontmatter 解析结果）。

    Attributes:
        skill_id: 技能唯一 id（如 skill.bridge.timer）。
        version: 版本号（如 v1）。
        description: 一句话能力描述（进 L0 brief）。
        triggers: 触发词表（0-LLM 确定性引导用，guardrails SKILL_HINTS 之外的第二来源）。
        cost_hint: 预估加载 token。
        text: 技能正文（frontmatter 之后的 Markdown）。
    """

    skill_id: str
    version: str
    description: str
    triggers: tuple[str, ...]
    cost_hint: int
    text: str


def _parse_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    """解析 `---` 包裹的 frontmatter，返回 (元数据字典, 正文)。"""
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, raw
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, raw
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
    return meta, "\n".join(lines[end + 1 :]).strip()


def load_skill(skill_id: str) -> SkillMeta:
    """按 skill_id 加载技能包元数据与正文。

    Args:
        skill_id: 技能句柄（合法字符白名单）。

    Returns:
        SkillMeta。

    Raises:
        ValueError: skill_id 非法（路径穿越防护）或 frontmatter 缺 description。
        FileNotFoundError: SKILL.md 不存在（fail-closed，不返回空正文）。
    """
    if not _SKILL_ID_RE.fullmatch(skill_id):
        raise ValueError(f"invalid skill_id: {skill_id!r}")
    path = _skills_dir() / skill_id / "SKILL.md"
    if not path.is_file():
        raise FileNotFoundError(f"skill not found: {skill_id}")
    meta, text = _parse_frontmatter(path.read_text(encoding="utf-8"))
    description = meta.get("description", "")
    if not description:
        raise ValueError(f"skill frontmatter missing description: {skill_id}")
    triggers_raw = meta.get("triggers", "").replace("，", ",")
    triggers = tuple(t.strip() for t in triggers_raw.split(",") if t.strip())
    return SkillMeta(
        skill_id=meta.get("skill_id", skill_id),
        version=meta.get("version", "v0"),
        description=description,
        triggers=triggers,
        cost_hint=int(meta.get("cost_hint", "0")),
        text=text,
    )


def scan_skills() -> tuple[SkillMeta, ...]:
    """扫描技能库全部 `<dir>/SKILL.md`，按 skill_id 排序（确定性）。"""
    directory = _skills_dir()
    if not directory.is_dir():
        return ()
    result = [load_skill(path.parent.name) for path in sorted(directory.glob("*/SKILL.md"))]
    return tuple(sorted(result, key=lambda m: m.skill_id))
