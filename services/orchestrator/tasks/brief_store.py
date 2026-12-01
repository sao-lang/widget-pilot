"""ADR-028 目标1：任务书（task_brief）存储端口与 PG 实现。

任务书 = interp_context 的持久化形态：任务创建时即落库（kind=initial），
合并/续做只新增行（kind=merged/continuation，parent_brief_id 指向父任务书）——
**append-only，绝不 UPDATE 旧行**。契约形状见 packages/contracts/task_brief.schema.json。

类型契约：TaskBriefData.payload 恒为 JsonObject（任务书快照的 JSON 聚集口）；
TaskBriefStorePort 是 append-only 端口的静态契约，PG 实现与测试替身按结构 conform；
PG 行在 _brief_from_row 内经最小行视图收窄，cast 只影响静态类型、运行取值不变。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol, cast

from packages.agent_core.types import JsonObject
from services.orchestrator.tasks.states import TaskState

__all__ = [
    "MAX_CONTINUATIONS_PER_TASK",
    "TaskBriefData",
    "TaskBriefStorePort",
    "brief_id_for_task",
]


MAX_CONTINUATIONS_PER_TASK = 5
"""续做频控阈值（ADR-028 决策7 用户默认拍板）：同任务最多 5 次续做。"""


def brief_id_for_task(task_id: str) -> str:
    """任务书行稳定 id（每任务一份创建期任务书，重投幂等）。"""
    return f"brf_{task_id}"


@dataclass(frozen=True)
class TaskBriefData:
    """task_brief 一行（迁移 0028 字段的不可变快照）。"""

    brief_id: str
    task_id: str
    session_id: str
    kind: str  # BriefKind: initial / merged / continuation
    task_type: str  # BriefTaskType: create / modify / continue / cancel / query
    parent_brief_id: str | None
    source_description: str
    payload: JsonObject
    created_at: datetime | None = None

    @property
    def slots(self) -> JsonObject:
        """任务书槽位（payload.slots 窄口）。"""
        value = self.payload.get("slots")
        return value if isinstance(value, dict) else {}

    def merged_copy(
        self,
        *,
        slots: JsonObject,
        source_description: str,
        parent_brief_id: str | None,
        task_type: str,
    ) -> TaskBriefData:
        """派生合并行（kind=merged，指向父任务书）——append-only 合并的唯一合法构造。"""
        return replace(
            self,
            brief_id="",
            kind="merged",
            task_type=task_type,
            parent_brief_id=parent_brief_id or self.brief_id,
            source_description=source_description,
            payload={**self.payload, "slots": slots},
        )


class TaskBriefStorePort(Protocol):
    """任务书存储端口（append-only 语义由实现保证）。"""

    def append(self, brief: TaskBriefData) -> None:
        """追加一行；同 brief_id 重放幂等（不报错不覆盖）。"""
        ...

    def latest_for_task(self, task_id: str) -> TaskBriefData | None:
        """取该任务最新任务书（续做/合并读入口）。"""
        ...

    def has_for_task(self, task_id: str) -> bool:
        """该任务是否已有任务书（直路落库幂等判据）。"""
        ...

    def count_continuations(self, task_id: str) -> int:
        """统计指向该任务的 continuation 行数（频控判据）。"""
        ...


class _BriefRowView(Protocol):
    """PG 行的最小读视图：只声明 _brief_from_row 实际访问的字段。"""

    id: object
    task_id: object
    session_id: object
    kind: object
    task_type: object
    parent_brief_id: str | None
    source_description: object
    payload: JsonObject | None
    created_at: datetime | None


def _brief_from_row(row: object) -> TaskBriefData:  # pragma: no cover - PG 集成覆盖
    """ORM 行 → 不可变快照（行视图只收窄静态类型，运行读取路径不变）。"""
    r = cast(_BriefRowView, row)  # 行由 TaskBriefRow 查询产出，字段形态由 schema 固定
    return TaskBriefData(
        brief_id=str(r.id),
        task_id=str(r.task_id),
        session_id=str(r.session_id),
        kind=str(r.kind),
        task_type=str(r.task_type),
        parent_brief_id=r.parent_brief_id,
        source_description=str(r.source_description),
        payload=dict(r.payload or {}),
        created_at=getattr(r, "created_at", None),
    )


class PgTaskBriefStore:
    """PG 实现：append-only（INSERT ON CONFLICT DO NOTHING，无 UPDATE 路径）。"""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _session(self):  # pragma: no cover - PG 集成覆盖
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from services.control_plane.db import sync_dsn

        if not hasattr(self, "_engine"):
            # 全仓同步驱动统一 pg8000（db.sync_dsn 归一，缺 psycopg2 也能跑）。
            self._engine = create_engine(sync_dsn(self._dsn), pool_pre_ping=True)
        return Session(self._engine)

    def append(self, brief: TaskBriefData) -> None:  # pragma: no cover - PG 集成覆盖
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from services.control_plane.models_task_brief import TaskBriefRow

        values = {
            "id": brief.brief_id,
            "task_id": brief.task_id,
            "session_id": brief.session_id,
            "kind": brief.kind,
            "task_type": brief.task_type,
            "parent_brief_id": brief.parent_brief_id,
            "source_description": brief.source_description,
            "payload": dict(brief.payload),
        }
        with self._session() as session:
            stmt = pg_insert(TaskBriefRow).values(**values)
            stmt = stmt.on_conflict_do_nothing(index_elements=["id"])
            session.execute(stmt)
            session.commit()

    def latest_for_task(self, task_id: str) -> TaskBriefData | None:  # pragma: no cover
        from sqlalchemy import select

        from services.control_plane.models_task_brief import TaskBriefRow

        with self._session() as session:
            row = session.execute(
                select(TaskBriefRow)
                .where(TaskBriefRow.task_id == task_id)
                .order_by(TaskBriefRow.created_at.desc(), TaskBriefRow.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            return _brief_from_row(row) if row is not None else None

    def has_for_task(self, task_id: str) -> bool:  # pragma: no cover - PG 集成覆盖
        return self.latest_for_task(task_id) is not None

    def count_continuations(self, task_id: str) -> int:  # pragma: no cover - PG 集成覆盖
        from sqlalchemy import func, select

        from services.control_plane.models_task_brief import TaskBriefRow

        with self._session() as session:
            return int(
                session.execute(
                    select(func.count())
                    .select_from(TaskBriefRow)
                    .where(TaskBriefRow.parent_brief_id == brief_id_for_task(task_id))
                    .where(TaskBriefRow.kind == "continuation")
                ).scalar_one()
            )


def is_continuable_state(state: str) -> bool:
    """任务行状态可续做判定（终态降任务级：CANCELLED/FAILED/DONE/挂起均可定位）。"""
    return state in {
        TaskState.DONE.value,
        TaskState.FAILED.value,
        TaskState.CANCELLED.value,
        TaskState.AWAITING_INPUT.value,
    }
