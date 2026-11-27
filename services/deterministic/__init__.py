"""意图识别 0-LLM 通道（ADR-013 §9 / ADR-024 修订 v2）：解释 + 信息准备 + 交主 LLM。

默认信息准备路径零云端 LLM（本地 kNN 兜底不算 LLM）；代码生成统一由主 LLM
完成（channel 不产代码、不进沙箱、无返工入口），经 llm_artifact 物化三门禁成包。
"""
from services.deterministic.channel import run_deterministic
from services.deterministic.spec_contract import assert_valid_spec, build_manifest

__all__ = [
    "assert_valid_spec",
    "build_manifest",
    "run_deterministic",
]
