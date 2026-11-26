"""M19 拷问修复：experiment_card 补 decided_by 列 + eval_case_index 改复合主键。

- decided_by：decide 决策人（原误写 created_by，拷问 M3）。
- eval_case_index 复合主键 (dataset_id, dataset_rev, case_id)：同 case 可跨 rev
  存在（E5 不可变升版），原单列 PK 会让升版插入冲突。

幂等守卫（has_column / has_table），downgrade 逆序。
Revision ID 长度 <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0027_m19_audit_fix"
down_revision = "0026_m17m18m19"
branch_labels = None
depends_on = None


def _has_column(inspector: sa.Inspector, table: str, column: str) -> bool:
    """幂等列守卫（本仓 SQLAlchemy 2.1 无 Inspector.has_column）。"""
    return any(c["name"] == column for c in inspector.get_columns(table))


def _has_table(inspector: sa.Inspector, table: str) -> bool:
    return table in inspector.get_table_names()


def upgrade() -> None:
    """补 decided_by 列；eval_case_index 重建为复合主键。"""
    inspector = sa.inspect(op.get_bind())
    if _has_table(inspector, "experiment_card") and not _has_column(
        inspector, "experiment_card", "decided_by"
    ):
        op.add_column(
            "experiment_card",
            sa.Column("decided_by", sa.Text(), nullable=False, server_default=""),
        )
    if _has_table(inspector, "eval_case_index"):
        pk = inspector.get_pk_constraint("eval_case_index")
        if pk and pk.get("constrained_columns") == ["case_id"]:
            op.drop_table("eval_case_index")
            op.create_table(
                "eval_case_index",
                sa.Column("dataset_id", sa.Text(), nullable=False),
                sa.Column("dataset_rev", sa.Integer(), nullable=False),
                sa.Column("case_id", sa.Text(), nullable=False),
                sa.Column("case_rev", sa.Integer(), nullable=False, server_default="1"),
                sa.Column("dedup_hash", sa.Text(), nullable=False),
                sa.Column("tags", JSONB(), nullable=False, server_default="{}"),
                sa.Column("payload", JSONB(), nullable=False, server_default="{}"),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
                sa.PrimaryKeyConstraint("dataset_id", "dataset_rev", "case_id"),
                sa.UniqueConstraint("dataset_id", "dataset_rev", "dedup_hash", name="uq_eval_case_dedup"),
            )
            op.create_index("ix_eval_case_dataset", "eval_case_index", ["dataset_id", "dataset_rev"])


def downgrade() -> None:
    """逆序还原（dev 库专用；历史数据不保）。"""
    inspector = sa.inspect(op.get_bind())
    if _has_table(inspector, "eval_case_index"):
        pk = inspector.get_pk_constraint("eval_case_index")
        if pk and pk.get("constrained_columns", [])[:2] == ["dataset_id", "dataset_rev"]:
            op.drop_table("eval_case_index")
            op.create_table(
                "eval_case_index",
                sa.Column("case_id", sa.Text(), primary_key=True),
                sa.Column("dataset_id", sa.Text(), nullable=False),
                sa.Column("dataset_rev", sa.Integer(), nullable=False),
                sa.Column("dedup_hash", sa.Text(), nullable=False),
                sa.Column("tags", JSONB(), nullable=False, server_default="{}"),
                sa.Column("payload", JSONB(), nullable=False, server_default="{}"),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            )
    if _has_table(inspector, "experiment_card") and _has_column(
        inspector, "experiment_card", "decided_by"
    ):
        op.drop_column("experiment_card", "decided_by")
