"""M11 告警结构测试（FR-10 / I11）：每条告警必带 traceId + runbook（A17/A22）。"""
from __future__ import annotations

import pytest

from services.control_plane.governance.alerts import AlertEvent, AlertManager


def test_alert_structure_requires_both_fields() -> None:
    mgr = AlertManager()
    alert = mgr.fire("UNSAFE_ACTION_RATE", 0.1, trace_id="t-1", runbook_ref="rb-1")
    assert isinstance(alert, AlertEvent)
    assert alert.trace_id and alert.runbook_ref
    assert alert.state == "FIRING"


@pytest.mark.parametrize("missing", ["trace", "runbook"])
def test_alert_rejects_missing_provenance(missing: str) -> None:
    mgr = AlertManager()
    trace = "" if missing == "trace" else "t-1"
    runbook = "" if missing == "runbook" else "rb-1"
    with pytest.raises(ValueError):
        mgr.fire("COST_P95", 12.0, trace_id=trace, runbook_ref=runbook)
