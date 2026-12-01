"""M19 真 PG：数据集发布（E5 不可变升版）+ 实验卡状态机（E17 灰度衔接）。

PG 不可达则 skip。前置：迁移 0026。
"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any, cast

import pytest

from packages.agent_core.errors import CoreError
from packages.agent_core.types import JsonObject
from services.control_plane.db import make_session_factory
from services.control_plane.models import EvalCaseIndex
from services.eval_runner.experiments.cards import ExperimentStore
from tests.support.pg import pg_available, pg_connection, pg_execute

PG_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"

pytestmark = pytest.mark.skipif(not pg_available(PG_DSN), reason="PG 未就绪")


def _cases(n: int = 2) -> list[dict]:
    cases = []
    for i in range(n):
        cases.append({
            "id": f"case-{i}", "case_rev": 1, "source": "expert",
            "dataset_kind": "golden",
            "input": {"description": f"做一个 2x2 时钟变体 {i}", "grid": "2x2"},
            "assertions": [{"type": "spec_schema_valid"}],
            "tags": {"widget_type": "clock", "grid": "2x2", "has_attachment": False},
            "min_run_times": 1,
        })
    return cases


def _clean() -> None:
    with pg_connection(PG_DSN) as conn:
        pg_execute(conn, "DELETE FROM experiment_card WHERE experiment_id LIKE 'exp-m19%'")
        pg_execute(conn, "DELETE FROM eval_case_index WHERE dataset_id = 'ds-m19'")
        pg_execute(conn, "DELETE FROM eval_dataset WHERE dataset_id = 'ds-m19'")


@pytest.fixture(autouse=True)
def _setup() -> Iterator[None]:
    _clean()
    yield
    _clean()


def test_dataset_publish_immutable_versioning() -> None:
    """E5：发布幂等（同内容同 rev）；改内容升 rev 不可改旧版。"""
    store = ExperimentStore(PG_DSN)
    cases = _cases()
    r1 = store.publish_dataset("ds-m19", "golden", cases, created_by="curator-1")
    assert r1["dataset_rev"] == 1 and r1["case_count"] == 2
    r2 = store.publish_dataset("ds-m19", "golden", cases, created_by="curator-1")
    assert r2["dataset_rev"] == 1  # 同内容幂等
    modified = [dict(c, input={"description": c["input"]["description"] + " 改", "grid": "2x2"})
                for c in cases]
    # cast 仅静态收口数据集载荷类型；运行时字典内容与断言不变。
    r3 = store.publish_dataset("ds-m19", "golden", cast(list[JsonObject], modified),
                               created_by="curator-1")
    assert r3["dataset_rev"] == 2  # 升版
    # cast 仅静态收窄 JsonValue；运行时清单与断言不变。
    listing = cast(list[dict[str, Any]], store.list_datasets())
    assert any(d["dataset_id"] == "ds-m19" and int(d["dataset_rev"]) == 2 for d in listing)
    # case 索引已落
    factory = make_session_factory(PG_DSN)
    with factory() as session:
        n = session.query(EvalCaseIndex).filter(
            EvalCaseIndex.dataset_id == "ds-m19").count()
    assert n >= 2


def test_experiment_lifecycle_and_gate_linkage() -> None:
    """E17：DRAFT→RUNNING→ANALYZED→DECIDED；GATE_FAIL+ADOPT 可记录（M11 前置检查拒放行）。"""
    store = ExperimentStore(PG_DSN)
    store.publish_dataset("ds-m19", "golden", _cases(), created_by="curator-1")
    card = store.create(
        experiment_id="exp-m19-1", hypothesis="sandbox 段 SPEC 不符占 34%，假设 X 能降至此 <20%",
        change_type="prompt", dataset_id="ds-m19", dataset_rev=1,
        config_snapshot={"model_config_version": "v1"}, regression_scope={"golden": True},
        created_by="admin-1",
    )
    assert card["state"] == "DRAFT"
    # 未 RUNNING 直接 analyze → 状态冲突（409 语义）
    with pytest.raises(CoreError) as exc:
        store.analyze("exp-m19-1", verdict="GATE_OK", metrics_diff=[])
    assert exc.value.code == "CONTRACT_MISMATCH"
    card = store.start("exp-m19-1", baseline_run_id="run-b", candidate_run_id="run-c")
    assert card["state"] == "RUNNING"
    card = store.analyze("exp-m19-1", verdict="GATE_FAIL",
                         metrics_diff=[{"metric": "first_pass", "slice": "all",
                                        "baseline": 0.5, "candidate": 0.6,
                                        "ci95": [0.55, 0.65]}])
    assert card["state"] == "ANALYZED" and card["verdict"] == "GATE_FAIL"
    # E17：GATE_FAIL 也可记录 ADOPT（判定与放行分离；M11 前置检查据 verdict 拒绝）
    card = store.decide("exp-m19-1", "ADOPT", adr_ref="docs/adr/ADR-9xx.md", decided_by="admin-1")
    assert card["state"] == "DECIDED" and card["decision"] == "ADOPT"
    # 未 ANALYZED 就 decide → 冲突
    with pytest.raises(CoreError) as exc:
        store.decide("exp-m19-1", "REJECT", adr_ref="x", decided_by="a")
    assert exc.value.code == "CONTRACT_MISMATCH"
