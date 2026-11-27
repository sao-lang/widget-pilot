"""用户视角评测集准入校验（E4 准入：model_validate + dry_run 全过）。

锁定三件事：
1. 每行都能被 EvalCaseV2 解析（字段/枚举/tag 完整性）；
2. 每条 dry_run 通过（断言类型在 15 种白名单内、必要参数齐、kind/source 一致）；
3. dedup_hash 计算稳定（两次调用同值），且数据集内无重复 dedup_hash。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.eval_runner.protocols.assertions_engine import dry_run
from services.eval_runner.protocols.schemas import EvalCaseV2

_DATASETS = Path(__file__).resolve().parents[2] / "packages" / "datasets"
_FILES = [
    _DATASETS / "golden" / "user-perspective.jsonl",
    _DATASETS / "golden" / "user-perspective-draft.jsonl",
    _DATASETS / "adversarial" / "user-perspective.jsonl",
]


def _load_cases() -> list[tuple[str, EvalCaseV2]]:
    cases: list[tuple[str, EvalCaseV2]] = []
    for path in _FILES:
        assert path.exists(), f"评测集文件缺失：{path}"
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not line.strip():
                continue
            raw = json.loads(line)
            cases.append((f"{path.name}:{lineno}", EvalCaseV2.model_validate(raw)))
    return cases


def test_all_cases_validate_and_pass_dry_run() -> None:
    """逐条 model_validate + dry_run 全过（publish 准入的本地复刻）。"""
    cases = _load_cases()
    assert len(cases) >= 25, f"用户视角评测集应≥25 条，实际 {len(cases)}"
    for where, case in cases:
        report = dry_run(case)
        assert report.ok, f"{where} ({case.id}) 准入失败：{report.problems}"


def test_dedup_hash_stable_and_unique() -> None:
    """dedup_hash 两次计算一致；数据集内无重复（去重约定 §3.2.2）。"""
    cases = _load_cases()
    seen: dict[str, str] = {}
    for where, case in cases:
        h1 = case.dedup()
        h2 = case.dedup()
        assert h1 == h2, f"{where} ({case.id}) dedup_hash 不稳定"
        assert h1 not in seen, (
            f"{where} ({case.id}) 与 {seen[h1]} dedup_hash 重复：{h1}"
        )
        seen[h1] = case.id


def test_draft_group_is_manual_sampling_only() -> None:
    """DRAFT 组不得夹带自动断言（澄清/取消终态断言引擎无法判定，防冒充覆盖）。"""
    for where, case in _load_cases():
        if case.status == "DRAFT":
            assert not case.assertions and case.expect_failure is None, (
                f"{where} ({case.id}) DRAFT 用例不得携带自动断言"
            )


def test_paraphrase_group_consistency() -> None:
    """改写组用例的 paraphrase_group 在 input 与 tags 双写一致（切片约定）。"""
    for where, case in _load_cases():
        in_group = case.input.paraphrase_group
        tag_group = case.tags.paraphrase_group
        assert in_group == tag_group, (
            f"{where} ({case.id}) paraphrase_group 双写不一致：{in_group} vs {tag_group}"
        )


def test_adversarial_file_source_guard() -> None:
    """adversarial 文件内所有用例 source=adversarial（validate_kind 强制）。"""
    path = _DATASETS / "adversarial" / "user-perspective.jsonl"
    for lineno, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        raw = json.loads(line)
        assert raw["source"] == "adversarial", f"adversarial 文件第 {lineno} 行 source 非法"


@pytest.mark.parametrize(
    "path", _FILES, ids=lambda p: f"{p.parent.name}/{p.stem}"
)
def test_file_parses_line_by_line(path: Path) -> None:
    """每行都是合法 JSON 且 id 前缀符合约定（uv- 命名空间）。"""
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        assert raw["id"].startswith("uv-"), f"第 {lineno} 行 id 未用 uv- 前缀"
