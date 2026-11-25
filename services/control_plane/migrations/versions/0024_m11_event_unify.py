"""M11 agent_event 双轨收敛：drop agent_event_mirror，统一到 ADR-008 agent_event_history。

2026-11-26 合并清理：M10/M11 worktree 与 ADR-008/012 worktree 并行开发各自建了
agent_event PG 存储（0020_agent_event_history 与 0023 内的 agent_event_mirror），
镜像列是历史表子集、写入同一事件流属重复存储。TraceCollector 已改写统一历史表，
本迁移物理删除镜像表（downgrade 重建以保持双向可回滚）。

幂等守卫（has_table），downgrade 逆序重建。
Revision ID 长度 <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0024_m11_event_unify"
down_revision = "0023_m10_m11"
branch_labels = None
depends_on = None

_TABLE = "agent_event_mirror"


def _has_table(inspector: sa.Inspector, table: str) -> bool:
    """幂等表存在性守卫（本仓 SQLAlchemy 2.1 无 has_table）。"""
    return table in inspector.get_table_names()


def upgrade() -> None:
    """删镜像表与索引/约束（存在才删，幂等）。"""
    inspector = sa.inspect(op.get_bind())
    if not _has_table(inspector, _TABLE):
        return
    op.drop_constraint("uq_agent_event_mirror", _TABLE, type_="unique")
    op.drop_index("ix_agent_event_mirror_session_seq", table_name=_TABLE)
    op.drop_table(_TABLE)


def downgrade() -> None:
    """重建镜像表（合并前 0023 的形态，供回滚到收敛前状态）。"""
    inspector = sa.inspect(op.get_bind())
    if _has_table(inspector, _TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text(), nullable=False, server_default=""),
        sa.Column("payload", JSONB(), nullable=False, server_default="{}"),
        sa.Column("trace_id", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("row_id", sa.BigInteger(), primary_key=True, autoincrement=True),
    )
    op.create_index("ix_agent_event_mirror_session_seq", _TABLE, ["session_id", "seq"])
    op.create_unique_constraint("uq_agent_event_mirror", _TABLE, ["session_id", "seq"])
