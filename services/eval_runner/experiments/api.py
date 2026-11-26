"""M19 REST 路由（§4.1：数据集发布/实验卡生命周期/查询；curator/admin 权限）。

复用 M10 的四个评测执行端点（不在本模块重复定义）；本模块只挂"体系"端点。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, cast

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from packages.agent_core.errors import CoreError
from packages.contracts.types import ApiEnvelope, JsonObject
from services.eval_runner.experiments.cards import ExperimentStore
from services.eval_runner.protocols.assertions_engine import dry_run
from services.eval_runner.protocols.schemas import EvalCaseV2


def _envelope(data: JsonObject) -> ApiEnvelope:
    """统一成功响应包装（基线 §5.1）。"""
    return {
        "code": "OK", "message": "OK", "traceId": "",
        "retryable": False, "data": data,
    }


def _require_curator(user: UserLike) -> None:
    """数据集/实验写操作仅 curator（基线 Q2 扩展；同 governance 惯例）。"""
    if getattr(user, "role", "") not in ("curator", "admin"):
        raise HTTPException(403, {"code": "FORBIDDEN", "message": "curator only"})


class PublishReq(BaseModel):
    """数据集发布请求（POST /api/evals/datasets/publish）。"""

    dataset_id: str
    kind: str
    cases: list[JsonObject] = Field(min_length=1)
    created_by: str = ""


class ExperimentCreateReq(BaseModel):
    """实验卡创建请求（POST /api/evals/experiments）。"""

    experiment_id: str
    hypothesis: str
    change_type: str
    dataset_id: str
    dataset_rev: int
    config_snapshot: JsonObject = {}
    regression_scope: JsonObject = {}
    change_diff_ref: str = ""
    created_by: str = ""


class StartReq(BaseModel):
    """start 请求（触发 baseline/candidate 双跑引用）。"""

    baseline_run_id: str
    candidate_run_id: str


class AnalyzeReq(BaseModel):
    """analyze 请求（verdict 由 scoring/cross_check 产出）。"""

    verdict: str
    metrics_diff: list[JsonObject] = []


class DecideReq(BaseModel):
    """decide 请求（ANALYZED→DECIDED；不可改判）。"""

    decision: str
    adr_ref: str
    decided_by: str = ""


class UserLike(Protocol):
    """JWT 闭包注入的 user 最小形态（结构化子类型）。"""

    id: str


def register_eval_routes(
    app: FastAPI,
    dsn: str,
    current_user: Callable[[str | None], UserLike],
) -> None:
    """挂 M19 评测体系路由（user 依赖注入强制 JWT 鉴权）。"""
    from fastapi import Depends

    CurrentUser = Depends(current_user)
    store = ExperimentStore(dsn)

    @app.get("/api/evals/datasets")
    def list_datasets(user: UserLike = CurrentUser) -> ApiEnvelope:  # purity-exempt: user 是 JWT 鉴权依赖声明载体（Depends 强制），非未用参数
        """列数据集索引（§4.1）。"""
        return _envelope(cast(JsonObject, {"items": store.list_datasets(), "next_cursor": None}))

    @app.post("/api/evals/datasets/publish")
    def publish(req: PublishReq, user: UserLike = CurrentUser) -> ApiEnvelope:
        """发布数据集（准入质检 dry-run 全过才落库；422 指出问题项，E2-E4）。"""
        _require_curator(user)
        parsed: list[EvalCaseV2] = []
        problems: list[JsonObject] = []
        for raw in req.cases:
            try:
                case = EvalCaseV2.model_validate(raw)
            except ValueError as exc:
                problems.append({"case": str(raw.get("id", "?")), "problem": str(exc)[:200]})
                continue
            report = dry_run(case)
            if not report.ok:
                problems.append({"case": case.id, "problem": "; ".join(report.problems)})
            parsed.append(case)
        if problems:
            raise HTTPException(
                422, {"code": "CONTRACT_MISMATCH", "message": f"准入质检失败 {len(problems)} 项",
                      "detail": problems}
            )
        if problems:
            raise HTTPException(
                422, {"code": "CONTRACT_MISMATCH", "message": f"准入质检失败 {len(problems)} 项",
                      "detail": problems}
            )
        cases_json = [c.model_dump() for c in parsed]
        # created_by 以 JWT 身份为准（body 字段仅作备注，拷问 M4）
        result = store.publish_dataset(req.dataset_id, req.kind, cases_json, str(user.id))
        return _envelope(result)

    @app.post("/api/evals/experiments")
    def create_experiment(req: ExperimentCreateReq, user: UserLike = CurrentUser) -> ApiEnvelope:
        """建实验卡（必须引用已 PUBLISHED 数据集；202 语义由调用方轮询）。"""
        _require_curator(user)
        try:
            card = store.create(
                experiment_id=req.experiment_id, hypothesis=req.hypothesis,
                change_type=req.change_type, dataset_id=req.dataset_id,
                dataset_rev=req.dataset_rev, config_snapshot=req.config_snapshot,
                regression_scope=req.regression_scope, created_by=str(user.id),
                change_diff_ref=req.change_diff_ref,
            )
        except LookupError:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "dataset"}) from None
        except CoreError as exc:
            raise HTTPException(
                422 if exc.code == "INPUT_INVALID" else 409,
                {"code": exc.code, "message": str(exc)},
            ) from exc
        return _envelope(card)

    @app.get("/api/evals/experiments/{experiment_id}")
    def get_experiment(experiment_id: str, user: UserLike = CurrentUser) -> ApiEnvelope:  # purity-exempt: user 是 JWT 鉴权依赖声明载体
        """读实验卡（M11 灰度前置检查消费 decision 字段）。"""
        card = store.get(experiment_id)
        if card is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": experiment_id})
        return _envelope(card)

    @app.post("/api/evals/experiments/{experiment_id}/start")
    def start_experiment(experiment_id: str, req: StartReq, user: UserLike = CurrentUser) -> ApiEnvelope:
        """DRAFT→RUNNING（真实双跑由 M10 eval-runner 执行；此处登记 run 引用）。"""
        _require_curator(user)
        try:
            card = store.start(experiment_id, baseline_run_id=req.baseline_run_id,
                               candidate_run_id=req.candidate_run_id)
        except LookupError:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": experiment_id}) from None
        except CoreError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc
        return _envelope(card)

    @app.post("/api/evals/experiments/{experiment_id}/analyze")
    def analyze_experiment(experiment_id: str, req: AnalyzeReq, user: UserLike = CurrentUser) -> ApiEnvelope:
        """RUNNING→ANALYZED（verdict + 指标 diff 写卡）。"""
        _require_curator(user)
        try:
            card = store.analyze(experiment_id, verdict=req.verdict, metrics_diff=req.metrics_diff)
        except LookupError:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": experiment_id}) from None
        except CoreError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc)}) from exc
        return _envelope(card)

    @app.post("/api/evals/experiments/{experiment_id}/decide")
    def decide_experiment(experiment_id: str, req: DecideReq, user: UserLike = CurrentUser) -> ApiEnvelope:
        """ANALYZED→DECIDED（不可改判；GATE_FAIL+ADOPT 由 M11 前置检查拒放行，E17）。"""
        _require_curator(user)
        try:
            card = store.decide(experiment_id, req.decision, req.adr_ref, req.decided_by)
        except LookupError:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": experiment_id}) from None
        except CoreError as exc:
            status = 422 if exc.code == "INPUT_INVALID" else 409
            raise HTTPException(status, {"code": exc.code, "message": str(exc)}) from exc
        return _envelope(card)


__all__ = ["register_eval_routes"]
