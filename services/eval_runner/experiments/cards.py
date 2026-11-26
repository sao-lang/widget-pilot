"""M19 实验卡（§3.6B：状态机 DRAFT→RUNNING→ANALYZED→DECIDED，单写者）。

衔接：没有 DECIDED+ADOPT 的实验卡，M11 不允许放开灰度开关（前置检查消费
`get` 的 decision 字段）；decide 后不可改判（改判只能开新实验卡）。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from sqlalchemy import select

from packages.agent_core.errors import CoreError
from packages.contracts.types import JsonObject, JsonValue
from services.control_plane.audit.pg_ledger import PgAuditLedger
from services.control_plane.db import make_session_factory, session_scope
from services.control_plane.models import EvalCaseIndex, EvalDataset, ExperimentCard

_DECISIONS = ("ADOPT", "REJECT", "ITERATE", "ROLLBACK")
_CHANGE_TYPES = (
    "prompt", "recipe", "tier_rubric", "threshold", "model_provider",
    "guard_rule", "retrieval", "dataset", "capability_allowlist",
    "intent_cascade", "preference_rule", "checkpoint_state",
)


class ExperimentStore:
    """experiment_card / eval_dataset 的 PG 读写（真 PG，无内存兜底）。"""

    def __init__(self, dsn: str) -> None:
        """注入 PG DSN；同时挂审计账本（publish/decide 留证，设计 §7）。"""
        self._factory = make_session_factory(dsn)
        self._audit = PgAuditLedger(dsn)

    def create(
        self, *, experiment_id: str, hypothesis: str, change_type: str,
        dataset_id: str, dataset_rev: int, config_snapshot: JsonObject,
        regression_scope: JsonObject, created_by: str, change_diff_ref: str = "",
    ) -> JsonObject:
        """建 DRAFT 卡（E 前置：必须引用已 PUBLISHED 数据集）。

        Raises:
            CoreError: change_type 非法 / 数据集不存在或未 PUBLISHED（INPUT_INVALID）。
        """
        if change_type not in _CHANGE_TYPES:
            raise CoreError.business("INPUT_INVALID", "bad change_type", change_type)
        with session_scope(self._factory) as session:
            dataset = session.get(EvalDataset, dataset_id)
            if dataset is None:
                raise CoreError.business("INPUT_INVALID", "dataset not found", dataset_id)
            if dataset.state not in ("PUBLISHED", "FROZEN"):
                raise CoreError.business(
                    "INPUT_INVALID", f"dataset state {dataset.state} not publishable", dataset_id
                )
            card = ExperimentCard(
                experiment_id=experiment_id, hypothesis=hypothesis,
                change_type=change_type, change_diff_ref=change_diff_ref,
                config_snapshot=config_snapshot, dataset_id=dataset_id,
                dataset_rev=dataset_rev, regression_scope=regression_scope,
                created_by=created_by,
            )
            session.add(card)
        return self.get(experiment_id) or {}

    def start(self, experiment_id: str, *, baseline_run_id: str,
              candidate_run_id: str) -> JsonObject:
        """DRAFT→RUNNING（幂等：已 RUNNING 且同 run_id 直接返回）。"""
        with session_scope(self._factory) as session:
            card = session.get(ExperimentCard, experiment_id, with_for_update=True)
            if card is None:
                raise LookupError(experiment_id)
            if card.state == "RUNNING":
                return self.get(experiment_id) or {}
            if card.state != "DRAFT":
                raise CoreError.business(
                    "CONTRACT_MISMATCH", f"state {card.state} not startable", experiment_id
                )
            card.state = "RUNNING"
            card.baseline_run_id = baseline_run_id
            card.candidate_run_id = candidate_run_id
        return self.get(experiment_id) or {}

    def analyze(self, experiment_id: str, *, verdict: str,
                metrics_diff: list[JsonObject]) -> JsonObject:
        """RUNNING→ANALYZED（verdict 由 scoring/cross_check 产出，单写者）。"""
        with session_scope(self._factory) as session:
            card = session.get(ExperimentCard, experiment_id, with_for_update=True)
            if card is None:
                raise LookupError(experiment_id)
            if card.state != "RUNNING":
                raise CoreError.business(
                    "CONTRACT_MISMATCH", f"state {card.state} not analyzable", experiment_id
                )
            card.state = "ANALYZED"
            card.verdict = verdict
            card.metrics_diff = cast(JsonValue, metrics_diff)
        return self.get(experiment_id) or {}

    def decide(self, experiment_id: str, decision: str, adr_ref: str,
               decided_by: str) -> JsonObject:
        """ANALYZED→DECIDED（E17：GATE_FAIL 也允许记录 ADOPT，M11 前置检查拒放行）。"""
        if decision not in _DECISIONS:
            raise CoreError.business("INPUT_INVALID", "bad decision", decision)
        with session_scope(self._factory) as session:
            card = session.get(ExperimentCard, experiment_id, with_for_update=True)
            if card is None:
                raise LookupError(experiment_id)
            if card.state != "ANALYZED":
                raise CoreError.business(
                    "CONTRACT_MISMATCH", f"state {card.state} not decidable", experiment_id
                )
            # 设计 §7：实验 decide 写只追加审计（决策 + ADR 引用，X11 留证）
            _audit = getattr(self, "_audit", None)
            if _audit is not None:
                _audit.append(
                    decided_by, "", "EVAL_EXPERIMENT_DECIDE", decision,
                    {"experiment_id": experiment_id, "verdict": card.verdict,
                     "adr_ref": adr_ref}, "",
                )
            card.state = "DECIDED"
            card.decision = decision
            card.adr_ref = adr_ref
            card.decided_by = decided_by  # 拷问 M3：决策人走 decided_by 列（不再覆盖 created_by）
            card.decided_at = datetime.now(UTC)
        return self.get(experiment_id) or {}

    def get(self, experiment_id: str) -> JsonObject | None:
        """按 id 读卡；无记录 None。"""
        with session_scope(self._factory) as session:
            card = session.get(ExperimentCard, experiment_id)
            if card is None:
                return None
            return cast(JsonObject, {
                "experiment_id": card.experiment_id,
                "hypothesis": card.hypothesis,
                "change_type": card.change_type,
                "config_snapshot": _as_dict(card.config_snapshot),
                "dataset_id": card.dataset_id,
                "dataset_rev": int(card.dataset_rev),
                "regression_scope": _as_dict(card.regression_scope),
                "baseline_run_id": card.baseline_run_id,
                "candidate_run_id": card.candidate_run_id,
                "verdict": card.verdict,
                "metrics_diff": _as_list(card.metrics_diff),
                "state": card.state,
                "decision": card.decision,
                "adr_ref": card.adr_ref,
                "decided_by": card.decided_by,
            })

    def publish_dataset(self, dataset_id: str, kind: str, cases: list[JsonObject],
                        created_by: str) -> JsonObject:
        """数据集发布（DRAFT→PUBLISHED；dataset_rev 单调；I4 不可变，E5）。"""
        import hashlib
        import json as _json

        content = _json.dumps(cases, ensure_ascii=False, sort_keys=True)
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with session_scope(self._factory) as session:
            existing = session.get(EvalDataset, dataset_id)
            rev = 1
            if existing is not None:
                if existing.state not in ("DRAFT", "PUBLISHED"):
                    raise CoreError.business(
                        "CONTRACT_MISMATCH",
                        f"state {existing.state} not upgradable (FROZEN/DEPRECATED 需先废弃流程)",
                        dataset_id,
                    )
                if existing.content_hash == content_hash:
                    rev = int(existing.dataset_rev)  # 同内容幂等（E5：拒绝改旧版）
                else:
                    rev = int(existing.dataset_rev) + 1
                existing.dataset_rev = rev
                existing.state = "PUBLISHED"
                existing.case_count = len(cases)
                existing.content_hash = content_hash
            else:
                session.add(EvalDataset(
                    dataset_id=dataset_id, kind=kind, dataset_rev=rev,
                    state="PUBLISHED", case_count=len(cases),
                    content_hash=content_hash, created_by=created_by,
                ))
            # 写用例索引（dedup_hash 唯一键；同 rev 重发布幂等跳过）
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            from services.eval_runner.protocols.schemas import EvalCaseV2

            for raw in cases:
                parsed = EvalCaseV2.model_validate(raw)
                session.execute(
                    pg_insert(EvalCaseIndex)
                    .values(
                        case_id=parsed.id, dataset_id=dataset_id, dataset_rev=rev,
                        case_rev=parsed.case_rev, dedup_hash=parsed.dedup(),
                        tags=parsed.tags.model_dump(), payload=parsed.model_dump(),
                    )
                    .on_conflict_do_nothing()
                )
        # 设计 §7：数据集发布写只追加审计（dataset_rev + content_hash 留证）
        _audit = getattr(self, "_audit", None)
        if _audit is not None:
            _audit.append(
                created_by, "", "EVAL_DATASET_PUBLISH", "OK",
                {"dataset_id": dataset_id, "kind": kind, "dataset_rev": rev,
                 "content_hash": content_hash, "case_count": len(cases)}, "",
            )
        return {"dataset_id": dataset_id, "dataset_rev": rev,
                "case_count": len(cases), "content_hash": content_hash}

    def get_dataset(self, dataset_id: str) -> JsonObject | None:
        """读数据集索引行。"""
        with session_scope(self._factory) as session:
            row = session.get(EvalDataset, dataset_id)
            if row is None:
                return None
            return {
                "dataset_id": row.dataset_id, "kind": row.kind,
                "dataset_rev": int(row.dataset_rev), "state": row.state,
                "case_count": int(row.case_count), "content_hash": row.content_hash,
            }

    def list_datasets(self) -> list[JsonObject]:
        """列全部数据集（§4.1 GET /api/evals/datasets）。"""
        with session_scope(self._factory) as session:
            rows = session.scalars(select(EvalDataset).order_by(EvalDataset.dataset_id)).all()
        return [
            {"dataset_id": r.dataset_id, "kind": r.kind,
             "dataset_rev": int(r.dataset_rev), "state": r.state,
             "case_count": int(r.case_count)}
            for r in rows
        ]


def _as_dict(value: JsonValue) -> dict[str, JsonValue]:
    """JSONB 收窄为 dict（非 dict 形状返回空——列 server_default 保证正常路径恒 dict）。"""
    return dict(value) if isinstance(value, dict) else {}


def _as_list(value: JsonValue) -> list[JsonObject]:
    """JSONB 收窄为 list（元素逐项收窄为 dict）。"""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


__all__ = ["ExperimentStore"]
