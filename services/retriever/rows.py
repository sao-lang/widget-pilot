"""M10 硬过滤输入行类型（§3.2 流程 A step3）。

具名 dataclass 收窄硬过滤输入（源码纯净：禁动态容器）；
生产由 PgCorpusStore 从 ORM 行构造，测试显式注入同形结构。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HardFilterRow:
    """参与硬过滤的语料行最小投影（不含正文，先于语义召回）。"""

    id: str
    grid: str
    widget_type: str
    revoked: bool
