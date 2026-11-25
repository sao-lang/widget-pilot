"""M20 切换留痕：provider_switch 状态机表 + provider_health 探测历史（§6.1）。

provider_switch 每 switch_id 一行、状态经 UPDATE 推进（prev_hash 链防篡改，
推进加行锁防并发分叉）；provider_health 只追加。切换状态机推进的执行逻辑
等真实供应商与 M10/M18/M19 联动（登记 Open），本表先落库承载审计与回滚锚点。

幂等守卫（has_table），downgrade 逆序删。
Revision ID 长度 <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0025_provider_switch"
down_revision = "0024_m11_event_unify"
branch_labels = None
depends_on = None


def _has_table(inspector: sa.Inspector, table: str) -> bool:
    """幂等表存在性守卫（本仓 SQLAlchemy 2.1 无 has_table）。"""
    return table in inspector.get_table_names()


def upgrade() -> None:
    """建 provider_switch（状态机 + hash 链）与 provider_health（只追加探测史）。"""
    inspector = sa.inspect(op.get_bind())
    if not _has_table(inspector, "provider_switch"):
        op.create_table(
            "provider_switch",
            sa.Column("switch_id", sa.Text(), primary_key=True),
            sa.Column("switch_kind", sa.Text(), nullable=False),
            sa.Column("from_config_version", sa.Text(), nullable=False),
            sa.Column("to_config_version", sa.Text(), nullable=False),
            sa.Column("state", sa.Text(), nullable=False),
            sa.Column("regression_run_id", sa.Text(), nullable=True),
            sa.Column("shadow_report_ref", sa.Text(), nullable=True),
            sa.Column("canary_percent", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rollback_to_version", sa.Text(), nullable=True),
            sa.Column("prev_hash", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rolled_back_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not _has_table(inspector, "provider_health"):
        op.create_table(
            "provider_health",
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("provider", sa.Text(), nullable=False),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("status", sa.Text(), nullable=False),
            sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error_summary", sa.Text(), nullable=False, server_default=""),
        )


def downgrade() -> None:
    """删两表（逆序）。"""
    inspector = sa.inspect(op.get_bind())
    if _has_table(inspector, "provider_health"):
        op.drop_table("provider_health")
    if _has_table(inspector, "provider_switch"):
        op.drop_table("provider_switch")
