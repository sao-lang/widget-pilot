"""ADR-008 v0.3 历史事件表（§7A.3）：agent_event_history + 双索引。

事件 emit 双写 Redis Stream（实时）+ PG（历史翻页）；PG 写失败 fail-closed。
只落 L1/L2 受控摘要，原始 CoT 在 adapter 边界已剥离，不入库。
Revision ID <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0020_agent_event_history"
down_revision = "0019_m09_bundles"
branch_labels = None
depends_on = None

_TABLE = "agent_event_history"


def upgrade() -> None:
    """建历史事件表（幂等：has_table 守卫）。"""
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("seq", sa.BigInteger(), primary_key=True),
        sa.Column("session_id", sa.Text(), primary_key=True),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text(), nullable=False, server_default=""),
        sa.Column("payload", JSONB(), nullable=False, server_default="{}"),
        sa.Column("trace_id", sa.Text(), nullable=False, server_default=""),
        sa.Column("task_id", sa.Text(), nullable=True),
        sa.Column("turn", sa.Integer(), nullable=True),
        sa.Column("branch_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_agent_event_history_session_seq", _TABLE, ["session_id", "seq"])
    op.create_index(
        "ix_agent_event_history_session_kind_seq", _TABLE, ["session_id", "kind", "seq"]
    )


def downgrade() -> None:
    """逆序删索引与表（幂等）。"""
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    op.drop_index("ix_agent_event_history_session_kind_seq", table_name=_TABLE)
    op.drop_index("ix_agent_event_history_session_seq", table_name=_TABLE)
    op.drop_table(_TABLE)
