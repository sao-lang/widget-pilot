"""M17/M18/M19：trace 导出缓存 + 评测数据集索引 + 实验卡表（设计 §6.1）。

- trace_export_record：M18 导出幂等缓存（content_hash 为幂等键）。
- eval_dataset / eval_case_index：M19 五类评测集 PG 索引（JSONL 文件仍是单一
  事实来源，PG 只做查询与生命周期，§2 选型）。
- experiment_card：M19 实验卡（DRAFT→RUNNING→ANALYZED→DECIDED，单写者行锁）。

幂等守卫（has_table），downgrade 逆序删。
Revision ID 长度 <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0026_m17m18m19"
down_revision = "0025_provider_switch"
branch_labels = None
depends_on = None


def _has_table(inspector: sa.Inspector, table: str) -> bool:
    """幂等表存在性守卫（本仓 SQLAlchemy 2.1 无 has_table）。"""
    return table in inspector.get_table_names()


def upgrade() -> None:
    """建四张表 + 索引。"""
    inspector = sa.inspect(op.get_bind())
    if not _has_table(inspector, "trace_export_record"):
        op.create_table(
            "trace_export_record",
            sa.Column("export_ref", sa.Text(), primary_key=True),
            sa.Column("trace_id", sa.Text(), nullable=False),
            sa.Column("user_id", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_trace_export_trace", "trace_export_record", ["trace_id"])
    if not _has_table(inspector, "eval_dataset"):
        op.create_table(
            "eval_dataset",
            sa.Column("dataset_id", sa.Text(), primary_key=True),
            sa.Column("kind", sa.Text(), nullable=False),
            sa.Column("dataset_rev", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("state", sa.Text(), nullable=False, server_default="DRAFT"),
            sa.Column("case_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("content_hash", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_by", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if not _has_table(inspector, "eval_case_index"):
        op.create_table(
            "eval_case_index",
            sa.Column("case_id", sa.Text(), primary_key=True),
            sa.Column("dataset_id", sa.Text(), nullable=False),
            sa.Column("dataset_rev", sa.Integer(), nullable=False),
            sa.Column("case_rev", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("dedup_hash", sa.Text(), nullable=False),
            sa.Column("tags", JSONB(), nullable=False, server_default="{}"),
            sa.Column("payload", JSONB(), nullable=False, server_default="{}"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("dataset_id", "dataset_rev", "dedup_hash", name="uq_eval_case_dedup"),
        )
        op.create_index("ix_eval_case_dataset", "eval_case_index", ["dataset_id", "dataset_rev"])
    if not _has_table(inspector, "experiment_card"):
        op.create_table(
            "experiment_card",
            sa.Column("experiment_id", sa.Text(), primary_key=True),
            sa.Column("hypothesis", sa.Text(), nullable=False),
            sa.Column("change_type", sa.Text(), nullable=False),
            sa.Column("change_diff_ref", sa.Text(), nullable=False, server_default=""),
            sa.Column("config_snapshot", JSONB(), nullable=False, server_default="{}"),
            sa.Column("dataset_id", sa.Text(), nullable=False),
            sa.Column("dataset_rev", sa.Integer(), nullable=False),
            sa.Column("regression_scope", JSONB(), nullable=False, server_default="{}"),
            sa.Column("baseline_run_id", sa.Text(), nullable=True),
            sa.Column("candidate_run_id", sa.Text(), nullable=True),
            sa.Column("verdict", sa.Text(), nullable=True),
            sa.Column("metrics_diff", JSONB(), nullable=False, server_default="[]"),
            sa.Column("state", sa.Text(), nullable=False, server_default="DRAFT"),
            sa.Column("decision", sa.Text(), nullable=True),
            sa.Column("adr_ref", sa.Text(), nullable=True),
            sa.Column("created_by", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    """逆序删四张表。"""
    inspector = sa.inspect(op.get_bind())
    for table in ("experiment_card", "eval_case_index", "eval_dataset", "trace_export_record"):
        if _has_table(inspector, table):
            op.drop_table(table)
