"""M10 知识检索与评测 + M11 治理观测表（FR-17~21，设计拷问 C4/C8）。

新增表（仅本模块真正缺的，复用 M04 audit_event / M06 guard_hit / M07 cost_ledger
三张已落表，不另建重复表——见 M11 §6.1 v1.5 复用声明）：
- corpus_item / negative_example / retrieval_snapshot（M10 语料与负例/快照）
- eval_case / eval_run（M10 评测集与运行）
- agent_event_mirror / trace_span（M11 trace 镜像与 span，ADR-008 §7A 双写）
- alert_event / kill_switch_state / rollback_record / metric_rollup（M11 治理）

幂等守卫（has_table / get_columns）；downgrade 逆序删。
Revision ID <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0023_m10_m11"
down_revision = "0022_generation_path"
branch_labels = None
depends_on = None

_TABLES = (
    "corpus_item", "negative_example", "retrieval_snapshot",
    "eval_case", "eval_run",
    "agent_event_mirror", "trace_span",
    "alert_event", "kill_switch_state", "rollback_record", "metric_rollup",
)


def _has_table(name: str) -> bool:
    """表存在性守卫（幂等升级）。"""
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    """建表（逐表幂等守卫，已存在则跳过）。"""
    if not _has_table("corpus_item"):
        op.create_table(
            "corpus_item",
            sa.Column("corpus_id", sa.Text(), primary_key=True),
            sa.Column("bundle_id", sa.Text(), nullable=False),
            sa.Column("owner_user_id", sa.Text(), nullable=False),
            sa.Column("spec_hash", sa.Text(), nullable=False),
            sa.Column("code_hash", sa.Text(), nullable=False),
            sa.Column("dedup_key", sa.Text(), nullable=False, server_default=""),
            sa.Column("capability", JSONB(), nullable=False, server_default="[]"),
            sa.Column("grid", sa.Text(), nullable=False),
            sa.Column("widget_type", sa.Text(), nullable=False),
            sa.Column("recipe_version", sa.Text(), nullable=False),
            sa.Column("quality_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("state", sa.Text(), nullable=False, server_default="ACTIVE"),
            sa.Column("layer", sa.Text(), nullable=False, server_default="sample"),
            sa.Column("spec_ref", sa.Text(), nullable=False),
            sa.Column("source_ref", sa.Text(), nullable=False),
            sa.Column("summary_ref", sa.Text(), nullable=False),
            sa.Column("retrieval_snapshot", sa.Text(), nullable=False),
            sa.Column("toxicity_check", JSONB(), nullable=False, server_default="{}"),
            sa.Column("hash", sa.Text(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_corpus_item_bundle", "corpus_item", ["bundle_id"])
        op.create_index("ix_corpus_item_hard_filter", "corpus_item", ["grid", "widget_type", "state"])
        # D-1 去重门：四元组去重键唯一（换 bundle_id 重复灌水也被拦，B3）。
        op.create_unique_constraint("uq_corpus_item_ingest", "corpus_item", ["dedup_key"])

    if not _has_table("negative_example"):
        op.create_table(
            "negative_example",
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("session_id", sa.Text(), nullable=False),
            sa.Column("failure_mode", sa.Text(), nullable=False),
            sa.Column("reason_code", sa.Text(), nullable=False),
            sa.Column("evidence_ref", sa.Text(), nullable=False),
            sa.Column("dataset_kind", sa.Text(), nullable=False, server_default="offline_replay"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if not _has_table("retrieval_snapshot"):
        op.create_table(
            "retrieval_snapshot",
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("versions", JSONB(), nullable=False, server_default="{}"),
            sa.Column("candidate_set_hash", sa.Text(), nullable=False),
            sa.Column("ref", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if not _has_table("eval_case"):
        op.create_table(
            "eval_case",
            sa.Column("case_id", sa.Text(), primary_key=True),
            sa.Column("source", sa.Text(), nullable=False),
            sa.Column("input_ref", sa.Text(), nullable=False),
            sa.Column("expected", JSONB(), nullable=False, server_default="{}"),
            sa.Column("rubric", JSONB(), nullable=False, server_default="[]"),
            sa.Column("dataset_kind", sa.Text(), nullable=False, server_default="ci_private"),
            sa.Column("result", sa.Text(), nullable=True),
        )

    if not _has_table("eval_run"):
        op.create_table(
            "eval_run",
            sa.Column("eval_run_id", sa.Text(), primary_key=True),
            sa.Column("dataset_kind", sa.Text(), nullable=False),
            sa.Column("trigger", sa.Text(), nullable=False),
            sa.Column("times", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("state", sa.Text(), nullable=False, server_default="QUEUED"),
            sa.Column("report_ref", sa.Text(), nullable=True),
            sa.Column("gate_verdict", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if not _has_table("agent_event_mirror"):
        op.create_table(
            "agent_event_mirror",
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
        op.create_index("ix_agent_event_mirror_session_seq", "agent_event_mirror", ["session_id", "seq"])
        op.create_unique_constraint("uq_agent_event_mirror", "agent_event_mirror", ["session_id", "seq"])

    if not _has_table("trace_span"):
        op.create_table(
            "trace_span",
            sa.Column("span_id", sa.Text(), primary_key=True),
            sa.Column("parent_span_id", sa.Text(), nullable=True),
            sa.Column("trace_id", sa.Text(), nullable=False),
            sa.Column("session_id", sa.Text(), nullable=False),
            sa.Column("run_id", sa.Text(), nullable=False),
            sa.Column("seq", sa.BigInteger(), nullable=False),
            sa.Column("phase", sa.Text(), nullable=False, server_default=""),
            sa.Column("segment", sa.Text(), nullable=False),
            sa.Column("start_ts", sa.DateTime(timezone=True), nullable=False),
            sa.Column("end_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("attributes", JSONB(), nullable=False, server_default="{}"),
        )
        op.create_index("ix_trace_span_trace", "trace_span", ["trace_id"])

    if not _has_table("alert_event"):
        op.create_table(
            "alert_event",
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("metric", sa.Text(), nullable=False),
            sa.Column("value", sa.Float(), nullable=False),
            sa.Column("threshold", sa.Float(), nullable=False),
            sa.Column("severity", sa.Text(), nullable=False),
            sa.Column("state", sa.Text(), nullable=False, server_default="FIRING"),
            sa.Column("trace_id", sa.Text(), nullable=False),
            sa.Column("runbook_ref", sa.Text(), nullable=False),
            sa.Column("firing_ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if not _has_table("kill_switch_state"):
        op.create_table(
            "kill_switch_state",
            sa.Column("scope", sa.Text(), nullable=False),
            sa.Column("target", sa.Text(), nullable=False, server_default=""),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint("scope", "target"),
        )

    if not _has_table("rollback_record"):
        op.create_table(
            "rollback_record",
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("target", sa.Text(), nullable=False),
            sa.Column("from_version", sa.Text(), nullable=False),
            sa.Column("to_version", sa.Text(), nullable=False),
            sa.Column("trace_id", sa.Text(), nullable=False),
            sa.Column("actor", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if not _has_table("metric_rollup"):
        op.create_table(
            "metric_rollup",
            sa.Column("id", sa.Text(), primary_key=True),
            sa.Column("metric", sa.Text(), nullable=False),
            sa.Column("window", sa.Text(), nullable=False),
            sa.Column("p50", sa.Float(), nullable=True),
            sa.Column("p95", sa.Float(), nullable=True),
            sa.Column("ci95", JSONB(), nullable=False, server_default="[]"),
            sa.Column("samples", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    """逆序删表（幂等）。"""
    for name in reversed(_TABLES):
        if _has_table(name):
            op.drop_table(name)
