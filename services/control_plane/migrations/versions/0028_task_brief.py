"""任务书档案表 task_brief（ADR-028 目标1：同会话无限对话）。

Revision ID: 0028_task_brief
Revises: 0027_m19_audit_fix
Create Date: 2026-11-30

interp_context 不再仅内存透传：任务创建时即落库（kind=initial），合并/续做只
新增行（kind=merged/continuation，parent_brief_id 指向父任务书）——append-only，
绝不 UPDATE 旧行。payload 为完整任务书 JSON（task_brief.schema.json 契约）。
generation_task 表不加列不动结构；downgrade 逆向删表（幂等）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0028_task_brief"
down_revision = "0027_m19_audit_fix"
branch_labels = None
depends_on = None

_TABLE: str = "task_brief"


def upgrade() -> None:
    """建 task_brief 表 + 定位索引（幂等）。"""
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("task_type", sa.Text(), nullable=False),
        sa.Column("parent_brief_id", sa.Text(), nullable=True),
        sa.Column("source_description", sa.Text(), nullable=False),
        sa.Column(
            "payload",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(f"ix_{_TABLE}_task_id", _TABLE, ["task_id"])
    op.create_index(f"ix_{_TABLE}_session_created", _TABLE, ["session_id", "created_at"])


def downgrade() -> None:
    """回滚：删表（幂等）。"""
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(_TABLE):
        op.drop_table(_TABLE)
