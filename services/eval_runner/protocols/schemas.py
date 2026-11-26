"""M19 EvalCaseV2 / Assertion schema（设计 §6.2【契约约定】）。

契约物化：`packages/contracts/eval_case.schema.json`（与 Pydantic 模型同步测试强制）。
对 M10 EvalCase 的兼容承诺：原 8 字段语义全保留，`expected` 升级为结构化
`assertions[]`，`input_ref` 升级为内联 `input` fixture。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

_EVAL_KINDS = ("golden", "replay", "adversarial", "matrix")


class CaseTags(BaseModel):
    """切片标签体系（§3.2.3；切片维度固定，缺一即准入拒绝）。"""

    widget_type: str
    grid: str
    has_attachment: bool = False
    edge_type: str | None = None
    tier_expect: str | None = None
    paraphrase_group: str | None = None


class ExpectFailure(BaseModel):
    """对抗/边界集的期望失败（E9 反向断言；未按期望失败 = safety 一票否决）。"""

    reason_code: str
    at_segment: str
    at_most_repair: int = 2


class CaseInput(BaseModel):
    """内联输入 fixture（大附件仍走对象引用 hash）。"""

    description: str
    grid: str | None = None
    attachments: list[dict[str, str]] = Field(default_factory=list)
    paraphrase_group: str | None = None


class Assertion(BaseModel):
    """15 种确定性断言之一（§6.2；type 为判别字段，payload 其余为参数）。"""

    type: str
    expected: float | int | str | None = None
    segment: str | None = None
    code: str | None = None


class EvalCaseV2(BaseModel):
    """评测用例 V2（§6.2 完整定义；status/provenance 为生命周期与溯源字段）。"""

    id: str
    case_rev: int = 1
    source: Literal["history", "adversarial", "expert"]
    dataset_kind: Literal["golden", "replay", "adversarial", "matrix"]
    input: CaseInput
    assertions: list[Assertion] = Field(default_factory=list)
    expect_failure: ExpectFailure | None = None
    tags: CaseTags
    min_run_times: int = 1
    cost_budget: dict[str, float] | None = None
    status: Literal["DRAFT", "REVIEWING", "PUBLISHED", "DEPRECATED"] = "PUBLISHED"
    provenance: dict[str, str] = Field(default_factory=dict)
    dedup_hash: str = ""

    def dedup(self) -> str:
        """稳定去重 hash（§3.2.2：description+grid+附件 hash+assertions 摘要）。"""
        import hashlib

        att_hashes = "|".join(a.get("hash", "") for a in self.input.attachments)
        payload = (
            f"{self.input.description}|{self.input.grid}|{att_hashes}"
            f"|{json_assertions(self.assertions)}"
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def validate_kind(self) -> None:
        """kind 与 source 的一致性守卫（对抗集 source 必须 adversarial）。"""
        if self.dataset_kind not in _EVAL_KINDS:
            raise ValueError(f"bad dataset_kind: {self.dataset_kind}")
        if self.dataset_kind == "adversarial" and self.source != "adversarial":
            raise ValueError("adversarial dataset requires source=adversarial")


def json_assertions(assertions: list[Assertion]) -> str:
    """断言列表的规范化序列（去重 hash 输入）。"""
    import json

    return json.dumps(
        [a.model_dump() for a in assertions], ensure_ascii=False, sort_keys=True
    )


__all__ = ["Assertion", "CaseInput", "CaseTags", "EvalCaseV2", "ExpectFailure", "json_assertions"]
