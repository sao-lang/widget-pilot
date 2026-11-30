"""ADR-012 测试替身（桩只在 tests/support/，生产无内存实现）。"""
from __future__ import annotations

from dataclasses import dataclass

from services.control_plane.turns.branch import Branch


class FakeBranchAudit:
    """BranchAuditPort 测试替身：内存收集审计条目。"""

    def __init__(self) -> None:
        self.entries: list[dict[str, str]] = []

    def record(self, action: str, user_id: str, task_id: str, detail: str = "",
               trace_id: str = "") -> None:
        self.entries.append(
            {"action": action, "user_id": user_id, "task_id": task_id, "detail": detail,
             "trace_id": trace_id}
        )


@dataclass
class _Turn:
    index: int
    intent: str
    id: str = ""
    branch_id: str = "main"
    bundle_ref: str | None = None
    state: str = "PENDING"
    fact_summary_ref: str | None = None


class FakeBranchPort:
    """BranchPort 测试替身：内存分支/轮次表；turn_id 为真实锚点。"""

    def __init__(self, turns: list[tuple[int, str]] | None = None, owner_id: str = "u1") -> None:
        self.owner_id = owner_id
        self._turns: list[_Turn] = [
            _Turn(index=i, intent=intent, id=f"turn-{i}") for i, intent in (turns or [])
        ]
        self._branches: dict[str, Branch] = {
            "main": Branch(
                branch_id="main", task_id="t1", head_turn=len(self._turns),
                state="COMPLETED" if self._turns else "DRAFT",
                current_bundle_ref=None, forked_from=None, active=True,
            )
        }
        self._branch_turns: dict[str, list[_Turn]] = {"main": list(self._turns)}
        self._branch_bundles: dict[str, str | None] = {"main": None}
        self._active = "main"
        self._fork_counter = 0

    def set_turn_head(self, index: int, bundle_ref: str, state: str) -> None:
        for t in self._turns:
            if t.index == index:
                t.bundle_ref = bundle_ref
                t.state = state
        self._branch_bundles["main"] = bundle_ref

    def owner(self, task_id: str) -> str:
        return self.owner_id

    def get_turn(self, task_id: str, turn_id: str) -> tuple[str, int, str, str | None, str, str | None, str | None] | None:
        for t in self._turns:
            if t.id == turn_id:
                return (t.id, t.index, t.branch_id, t.bundle_ref, t.state, t.intent,
                        t.fact_summary_ref)
        return None

    def branches(self, task_id: str) -> list[Branch]:
        return list(self._branches.values())

    def get_branch(self, branch_id: str) -> Branch | None:
        return self._branches.get(branch_id)

    def turns_of(self, task_id: str, branch_id: str) -> list[int]:
        return [t.index for t in self._branch_turns.get(branch_id, [])]

    def bundle_ref_of(self, branch_id: str) -> str | None:
        return self._branch_bundles.get(branch_id)

    def create_branch(self, task_id: str, forked_from: int, bundle_ref: str | None, state: str,
                      *, intent: str = "") -> Branch:
        self._fork_counter += 1
        bid = f"b-{self._fork_counter:06x}"
        br = Branch(branch_id=bid, task_id=task_id, head_turn=0, state=state,
                    current_bundle_ref=bundle_ref, forked_from=forked_from, active=False)
        self._branches[bid] = br
        self._branch_turns[bid] = []
        self._branch_bundles[bid] = bundle_ref
        return br

    def append_turn(self, task_id: str, branch_id: str, intent: str,
                    *, parent_turn_id: str | None = None, bundle_ref: str | None = None,
                    fact_summary_ref: str | None = None) -> int:
        turns = self._branch_turns.setdefault(branch_id, [])
        index = len(turns) + 1
        turns.append(_Turn(index=index, intent=intent, id=f"{branch_id}-turn-{index}",
                           branch_id=branch_id, bundle_ref=bundle_ref,
                           fact_summary_ref=fact_summary_ref))
        br = self._branches[branch_id]
        self._branches[branch_id] = Branch(
            branch_id=br.branch_id, task_id=br.task_id, head_turn=index, state="RUNNING",
            current_bundle_ref=br.current_bundle_ref, forked_from=br.forked_from, active=br.active)
        return index

    def activate(self, task_id: str, branch_id: str) -> tuple[str, str | None]:
        br = self._branches[branch_id]
        self._active = branch_id
        self._branches = {
            bid: Branch(branch_id=b.branch_id, task_id=b.task_id, head_turn=b.head_turn,
                        state=b.state, current_bundle_ref=b.current_bundle_ref,
                        forked_from=b.forked_from, active=(bid == branch_id))
            for bid, b in self._branches.items()
        }
        return (br.state, self._branch_bundles.get(branch_id))
