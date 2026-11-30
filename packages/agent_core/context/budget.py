"""M03 上下文 token 计数 / 压缩 / 窗口化（§11.7 / §4.1）。

tiktoken 仅作纯计数工具库；超阈值只压缩 tool message，**保留任务契约与
已排除方案（excluded_approaches）**（X2 不变量）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from packages.agent_core.types import Message, State


def count_tokens(text: str) -> int:
    """tiktoken 纯计数；不可用时退化为字符数估算（不影响控制流）。"""
    try:
        import tiktoken
        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:  # noqa: BLE001 - tiktoken 计数失败降级为估算，观测不影响控制流
        return len(text) // 4 + 1


def compress_tool_messages(state: State, max_chars: int = 2000) -> str:
    """压缩 tool message 文本，但保留 excluded_approaches（不丢已排除方案）。"""
    preserved = "；已排除方案：" + "、".join(state.excluded_approaches) if state.excluded_approaches else ""
    spec_text = str(state.spec.model_dump())
    budget = max(0, max_chars - len(preserved))
    clipped = spec_text[:budget]
    return clipped + preserved


def assemble_messages(state: State) -> list[Message]:
    """默认槽位装配（context/slots.assemble 的便捷包装，避免循环依赖）。"""
    from packages.agent_core.context.slots import assemble
    from packages.agent_core.types import SlotConfig
    return assemble(state, SlotConfig())

MODEL_CONTEXT_WINDOW: int = 131072
"""模型上下文窗口默认值（与 infra/deploy/model_providers.yaml 各档
context_window=131072 同源快照；核心层不反向依赖 infra 配置）。"""


@dataclass(frozen=True)
class ContextBudget:
    """统一上下文预算分配器（§1.3-C）：总预算 → 各槽配额，确定性可复算。

    配额 = 比例 × 可用预算，附每槽兜底下限；契约/规程为固定段（caching 前缀
    最稳定部分不参与比例分配）。装配侧按配额逐槽裁剪——此前各槽各自
    max_tokens/字符截断，无总账口径（同 prompt 槽位间无预算协调）。
    """

    total_tokens: int
    """总预算（= 模型窗口 - 输出预留，经安全系数折减）。"""
    contract_tokens: int = 700
    """契约/规程固定段预算（caching 前缀，不随窗口缩放）。"""
    catalog_ratio: float = 0.12
    retrieval_ratio: float = 0.25
    attachment_ratio: float = 0.10
    memory_ratio: float = 0.08
    interp_ratio: float = 0.22
    """任务简报槽（ADR-024 v2 interp_context 渲染；0.28→0.22 让位任务书槽）。"""
    brief_ratio: float = 0.08
    """任务书槽（ADR-028 决策8）：续做任务档案全量配额（不随简报被挤占）。"""
    conclusion_ratio: float = 0.15
    floor_per_slot: int = 400
    """每槽兜底下限（比例算出过小值时保底，防槽位被挤没）。"""

    _RATIOS: ClassVar[dict[str, float]] = {}

    def __post_init__(self) -> None:
        ratios = {
            "catalog": self.catalog_ratio,
            "retrieval": self.retrieval_ratio,
            "attachment": self.attachment_ratio,
            "memory": self.memory_ratio,
            "interp": self.interp_ratio,
            "brief": self.brief_ratio,
            "conclusion": self.conclusion_ratio,
        }
        total = sum(ratios.values())
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"ContextBudget ratios must sum to 1.0, got {total}")
        object.__setattr__(self, "_RATIOS", ratios)

    def quota(self, slot: str) -> int:
        """单槽配额（确定性）；固定段直接返回，比例段 = ratio×total 保底下限。"""
        if slot == "contract":
            return self.contract_tokens
        ratio = self._RATIOS.get(slot)
        if ratio is None:
            raise KeyError(f"unknown slot: {slot}")
        return max(self.floor_per_slot, int(self.total_tokens * ratio))

    @classmethod
    def from_model_window(
        cls, window_tokens: int, *, output_reserve: int = 8192, safety_ratio: float = 0.9
    ) -> ContextBudget:
        """按模型窗口推导总预算：window - 输出预留，再乘安全系数。"""
        usable = max(1024, int((window_tokens - output_reserve) * safety_ratio))
        return cls(total_tokens=usable)
