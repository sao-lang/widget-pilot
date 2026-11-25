"""ADR-012 §4.1 分支模型：generation_task/task_turn 加 branch 列 + 约束变更 + 存量回填。

不改历史、不删审计：旧 task_turn 归入 main 分支，parent_turn_id 按同任务上一轮回填。
唯一约束 (task_id, turn_index) → (task_id, branch_id, turn_index)，同号不同分支并存。
Revision ID <=32（alembic_version varchar(32) 约束）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021_turn_branch"
down_revision = "0020_agent_event_history"
branch_labels = None
depends_on = None

_TASK = "generation_task"
_TURN = "task_turn"
_OLD_UQ = "uq_task_turn_task_turn"
_NEW_UQ = "uq_task_turn_task_branch_turn"


def _has_column(inspector: sa.Inspector, table: str, column: str) -> bool:
    """幂等列守卫（本仓 SQLAlchemy 2.1 无 has_column，按反射列名判定）。"""
    return any(item["name"] == column for item in inspector.get_columns(table))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    # generation_task：活动分支指针
    if not _has_column(insp, _TASK, "active_branch_id"):
        op.add_column(_TASK, sa.Column("active_branch_id", sa.Text(), nullable=False,
                                       server_default="main"))
    if not _has_column(insp, _TASK, "branch_head_turn"):
        op.add_column(_TASK, sa.Column("branch_head_turn", sa.Integer(), nullable=False,
                                       server_default="0"))
    if not _has_column(insp, _TASK, "root_task_id"):
        # ADR-012：分支行指向根任务（分支列表/归属校验用；main 行回填自身 id）
        op.add_column(_TASK, sa.Column("root_task_id", sa.Text(), nullable=True))
        op.execute(f"UPDATE {_TASK} SET root_task_id = id WHERE root_task_id IS NULL")
    # task_turn：分支归属 + 分叉来源
    if not _has_column(insp, _TURN, "branch_id"):
        op.add_column(_TURN, sa.Column("branch_id", sa.Text(), nullable=False,
                                       server_default="main"))
    if not _has_column(insp, _TURN, "parent_turn_id"):
        op.add_column(_TURN, sa.Column("parent_turn_id", sa.Text(), nullable=True))
    # 存量回填：parent_turn_id = 同任务上一轮 id（按 turn_index 窗口）
    op.execute(
        sa.text(
            "UPDATE task_turn t SET parent_turn_id = ("
            "  SELECT p.id FROM task_turn p"
            "  WHERE p.task_id = t.task_id AND p.branch_id = t.branch_id"
            "    AND p.turn_index = t.turn_index - 1"
            ") WHERE t.parent_turn_id IS NULL"
        )
    )
    # 唯一约束替换：drop 旧 + 建新（旧约束存在才 drop）
    names = {c["name"] for c in insp.get_unique_constraints(_TURN)}
    if _OLD_UQ in names:
        op.drop_constraint(_OLD_UQ, _TURN, type_="unique")
    if _NEW_UQ not in names:
        op.create_unique_constraint(_NEW_UQ, _TURN, ["task_id", "branch_id", "turn_index"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    names = {c["name"] for c in insp.get_unique_constraints(_TURN)}
    if _NEW_UQ in names:
        op.drop_constraint(_NEW_UQ, _TURN, type_="unique")
    # 复审修复（BLOCKER）：回退到无分支形态前必须归并分叉数据，否则同 (task_id, turn_index)
    # 在多个 branch 重复，重建旧唯一约束直接违反、downgrade→upgrade 闭环不可达。
    # 语义：分支是 ADR-012 引入的分叉产物，回退即丢弃非 main 分支；main 分支轮与根任务保留。
    # 顺序：先删非 main 分支的 task_turn（释放引用），再删分支 generation_task 行。
    if _has_column(insp, _TURN, "branch_id"):
        op.execute(
            sa.text(
                "DELETE FROM task_turn WHERE branch_id IS DISTINCT FROM 'main'"
            )
        )
    if _has_column(insp, _TASK, "root_task_id"):
        # 复审 Round1 B1：只删真正的分支行（root_task_id 指向另一个任务）。
        # 普通任务的 root_task_id 可能为 NULL（create_many 不写该列），
        # 用 IS DISTINCT FROM id 会把 NULL 也算作分支而误删全部普通任务。
        op.execute(
            sa.text(
                "DELETE FROM generation_task "
                "WHERE root_task_id IS NOT NULL AND root_task_id <> id"
            )
        )
    if _OLD_UQ not in names:
        op.create_unique_constraint(_OLD_UQ, _TURN, ["task_id", "turn_index"])
    if _has_column(insp, _TURN, "parent_turn_id"):
        op.drop_column(_TURN, "parent_turn_id")
    if _has_column(insp, _TURN, "branch_id"):
        op.drop_column(_TURN, "branch_id")
    if _has_column(insp, _TASK, "branch_head_turn"):
        op.drop_column(_TASK, "branch_head_turn")
    if _has_column(insp, _TASK, "root_task_id"):
        op.drop_column(_TASK, "root_task_id")
    if _has_column(insp, _TASK, "active_branch_id"):
        op.drop_column(_TASK, "active_branch_id")
