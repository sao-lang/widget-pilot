"""ADR-012 分支模型（§3.1 不改历史/分叉回退）：纯领域逻辑 + 端口，零 LLM。

purity-exempt-file: 本文件的 BranchPort/BranchAuditPort 是 @runtime_checkable Protocol
接口签名；方法体 `...` 是契约声明非占位，参数语义已在各方法 docstring 点名说明；
生产实现在 pg_branch.py，测试替身在 tests/support/adr012.py。

不改任何历史 task_turn（审计不删），回退=分叉新 branch + 恢复 bundle/state 快照 +
进入新一轮 RUNNING。SessionState 仍 8 值、ReasonCode 不新增。生产存储实现在
pg_branch.py；测试替身在 tests/support/adr012.py。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol, runtime_checkable
from uuid import uuid4


@dataclass(frozen=True)
class Branch:
    """一条分支（generation_task 活动分支的视图）。"""

    branch_id: str
    task_id: str
    head_turn: int
    state: str
    current_bundle_ref: str | None
    forked_from: int | None
    active: bool


@dataclass(frozen=True)
class ForkRequest:
    """编辑历史 turn 的请求（§5）。"""

    task_id: str
    turn_index: int
    description: str
    user_id: str
    allowed: bool = True  # 护栏同步校验结果；False → 拒绝分叉 + 审计


@dataclass(frozen=True)
class ForkResult:
    """分叉结果（§5：202 响应）。"""

    branch_id: str
    new_turn_index: int
    run_id: str
    state: str
    forked_from_turn_id: str


@dataclass(frozen=True)
class ActivateResult:
    """切分支结果（§5：200 响应）。"""

    active_branch_id: str
    state: str
    current_bundle_ref: str | None
    model_calls: int = 0  # 切分支不调模型（E03 可断言）


@runtime_checkable
class BranchPort(Protocol):
    """分支存储端口（生产 PG；测试替身在 tests/support/）。"""

    def owner(self, task_id: str) -> str:
        """任务所属 user_id（越权校验用）。"""
        ...

    def get_turn(
        self, task_id: str, turn_id: str
    ) -> tuple[str, int, str, str | None, str, str | None, str | None] | None:
        """按真实 turn_id 读分叉点：(id, turn_index, branch, bundle_ref, state, intent, fact_ref)。

        复审修复：第 7 项 fact_summary_ref 为分叉点事实快照，供新一轮回灌；旧分支不受影响。
        """
        ...

    def branches(self, task_id: str) -> list[Branch]:
        """该任务全部分支（GET /branches）；SQL 下推过滤。"""
        ...

    def get_branch(self, branch_id: str) -> Branch | None:
        ...

    def turns_of(self, task_id: str, branch_id: str) -> list[int]:
        """分支内轮次序列（旧分支完整保留）。"""
        ...

    def bundle_ref_of(self, branch_id: str) -> str | None:
        """分支 head 的 bundle_ref。"""
        ...

    def create_branch(
        self, task_id: str, forked_from: int, bundle_ref: str | None, state: str,
        *, intent: str = "",
    ) -> Branch:
        """创建新分支（advisory lock + 幂等键由实现保证）。"""
        ...

    def append_turn(
        self, task_id: str, branch_id: str, intent: str,
        *, parent_turn_id: str | None = None, bundle_ref: str | None = None,
        fact_summary_ref: str | None = None,
    ) -> int:
        """在分支内追加新一轮，返回新 turn_index；携带分叉点快照。"""
        ...

    def activate(self, task_id: str, branch_id: str) -> tuple[str, str | None]:
        """切换活动分支，返回 (恢复的 state, bundle_ref)；不调模型。"""
        ...


@runtime_checkable
class BranchAuditPort(Protocol):
    """分支审计端口（生产 PgBranchAudit 写 AuditLedger；测试替身在 tests/support/）。

    只记动作与归因，不记对话正文（ADR-008 §8 审计纪律）。
    trace_id 可选：分叉审计带分叉生成的真实 trace（contract f76a7264-breakpoint-fixes
    C3），缺省空串回落调用方既有语义。
    """

    def record(
        self, action: str, user_id: str, task_id: str, detail: str = "",
        trace_id: str = "",
    ) -> None: ...


class BranchService:
    """编辑历史 + 分支回退领域服务（零 LLM、纯端口注入）。"""

    def __init__(
        self,
        store: BranchPort,
        audit: BranchAuditPort,
        task_enqueuer: Callable[[dict[str, str | list[str] | None]], str] | None = None,
    ) -> None:
        self._store = store
        self._audit = audit
        self._enqueuer = task_enqueuer
        # 幂等键短窗缓存：(task_id, turn_index, description hash) → 首次分叉结果。
        # 生产注入带 TTL 的分布式缓存时替换此进程级映射（端口化留口，非测试桩）。
        self._idem: dict[str, ForkResult] = {}

    def fork(
        self,
        task_id: str,
        *,
        turn_id: str,
        description: str,
        user_id: str,
        allowed: bool = True,
        session_id: str | None = None,
    ) -> ForkResult:
        """从历史 turn（真实 UUID 锚点）分叉新分支，恢复快照后追加编辑轮。"""
        if self._store.owner(task_id) != user_id:
            self._audit.record("TURN_EDIT_REJECT", user_id, task_id, "forbidden")
            raise PermissionError("cross-user turn edit forbidden")
        if not allowed:
            # 护栏优先判定，审计归因准确（N3）
            self._audit.record("TURN_EDIT_REJECT", user_id, task_id, "guard_rejected")
            raise ValueError("edit description rejected by guardrail")
        turn = self._store.get_turn(task_id, turn_id)
        if turn is None:
            self._audit.record("TURN_EDIT_REJECT", user_id, task_id, "turn_not_found")
            raise ValueError(f"turn not found: {task_id}:{turn_id}")

        (
            found_id, turn_index, _branch_at, bundle_ref, state_at_turn,
            _intent, fact_ref,
        ) = turn
        idem = sha256(f"{task_id}:{turn_id}:{description}".encode()).hexdigest()
        if idem in self._idem:
            return self._idem[idem]

        new_branch = self._store.create_branch(
            task_id, forked_from=turn_index, bundle_ref=bundle_ref,
            state=state_at_turn, intent=description,
        )
        # 分叉点快照（bundle/fact/state/parent）随新轮写入，旧分支不动
        self._store.activate(task_id, new_branch.branch_id)
        new_index = self._store.append_turn(
            task_id, new_branch.branch_id, description,
            parent_turn_id=found_id, bundle_ref=bundle_ref,
            fact_summary_ref=fact_ref,
        )
        # B5/R2：新轮已追加→分支 head 态为 RUNNING，重新激活把会话指针同步到 RUNNING；
        # 否则会话停在分叉点的 COMPLETED，worker complete() 会因非 RUNNING 抛 ConflictError。
        self._store.activate(task_id, new_branch.branch_id)
        # C1（contract f76a7264-breakpoint-fixes）：fork 是新生成链路——生成新 trace_id
        # 随任务下传与审计。缺字段会被 dispatcher `_task_str(task[trace_id])` KeyError
        # fail-fast 卡死 PEL 并连续喂熔断失败计数（三处生产入队点中此处曾漏改）。
        trace_id = f"trace-{uuid4().hex[:12]}"
        self._audit.record(
            "TURN_EDIT_FORK", user_id, task_id, f"turn={found_id}", trace_id=trace_id,
        )
        # 复审修复（BLOCKER）：run_id 必须是真实 uuid4 业务 id。
        # 原实现拿 enqueuer 返回的 Redis Stream message id 当 run_id 且 payload 无 run_id 字段，
        # 导致 dispatcher 读到空串，checkpoint/cost 落入同一空命名空间污染分支隔离。
        run_id = str(uuid4())
        # 复审 Round1 B2：session_id 必须是真实会话 id（多任务场景 task_id != session_id）。
        # 原写死 task_id 使分支事件的 Redis stream key 落到 task id，前端订阅真实
        # session stream 永远收不到本轮修复的 branchId 归因。
        payload: dict[str, str | list[str] | None] = {
            "session_id": session_id or task_id,
            "user_id": user_id,
            "run_id": run_id,
            "trace_id": trace_id,
            "description": description,
            "task_id": task_id,
            "target_task_id": task_id,
            "branch_id": new_branch.branch_id,
            "parent_turn_id": found_id,
            # 复审修复（BLOCKER）：回灌分叉点真实 fact 快照；原写死空串使回退语义失真。
            "fact_summary_ref": fact_ref or "",
            # 复审修复（BLOCKER）：fork 已预置轮 index；dispatcher 分支场景复用，
            # 不再对 root task 另分配（否则两套 turn_index + id 产生两行、污染 root head）。
            "turn_index": str(new_index),
        }
        if self._enqueuer is not None:
            # ADR-012 §6 步骤3：新一轮复用编排流程（分支归因随 Task 透传）
            self._enqueuer(payload)
        result = ForkResult(
            branch_id=new_branch.branch_id, new_turn_index=new_index,
            run_id=run_id,
            state="RUNNING", forked_from_turn_id=found_id,
        )
        self._idem[idem] = result
        return result

    def list_branches(self, task_id: str, *, user_id: str) -> list[Branch]:
        """任务全部分支（旧分支保留可切回）；先做归属校验（S2）。"""
        if self._store.owner(task_id) != user_id:
            raise PermissionError("cross-user branch listing forbidden")
        return self._store.branches(task_id)

    def activate(self, task_id: str, branch_id: str, *, user_id: str) -> ActivateResult:
        """切活动分支：指针与 state 恢复到该分支 head，不产生新轮、不调模型。"""
        if self._store.owner(task_id) != user_id:
            raise PermissionError("cross-user branch activation forbidden")
        br = self._store.get_branch(branch_id)
        if br is None or br.task_id != task_id:
            raise ValueError(f"branch not found in task: {branch_id}")  # S3
        state, bundle_ref = self._store.activate(task_id, branch_id)
        self._audit.record("BRANCH_ACTIVATE", user_id, task_id, f"branch={branch_id}")
        return ActivateResult(
            active_branch_id=branch_id, state=state, current_bundle_ref=bundle_ref
        )
