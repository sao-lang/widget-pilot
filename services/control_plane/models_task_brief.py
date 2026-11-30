"""ADR-028 任务书 ORM 模型（表结构对齐迁移 0028_task_brief）。

独立文件（对齐 models_fact_summary.py 惯例，避免与并行改造的 models.py 冲突）；
append-only：生产代码无 UPDATE 路径。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Index, Text, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from packages.agent_core.types import JsonValue
from services.control_plane.models import Base

_TzDateTime = TIMESTAMP(timezone=True)


class TaskBriefRow(Base):
    """任务书行：每任务一份创建期任务书（id=brf_{task_id}），合并/续做新增行。"""

    __tablename__ = "task_brief"
    __table_args__ = (
        Index("ix_task_brief_task_id", "task_id"),
        Index("ix_task_brief_session_created", "session_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    parent_brief_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_description: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[JsonValue] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        _TzDateTime, nullable=False, server_default=func.now()
    )
