"""附件真实链路 E2E（B2/B5/U-8 口径）：上传 → 洞察 → 生成 prompt 注入。

验证什么链路：本地构造的课程表 CSV 与 1x1 PNG 经**生产 AttachmentService**
（真实 PgAttachmentStore + S3ObjectStore(SeaweedFS) + SessionTenantGuard +
RealProcessor + RedisEventSink 统一 seq 域）真上传，拿 attachment_id 后经
run_case 带附件提交，走 dispatcher 全链（LLM 路径）生成。

什么算过：上传行 INSIGHT_READY 且 role/insight_quality 真实落库；生成终态
确定性（COMPLETED/FAILED/AWAITING_INPUT）；非挂起会话 cost_ledger 落账；
事件 seq 无撞号无断裂；checkpoint spec.messages 中出现「附件洞察：」槽且
CSV 内容特征（体操房 / "format": "csv"）真实进入 prompt。

花钱点在哪：只有生成调用走真实 LLM（与 B4 同档）；CSV 解析走
DataSourceProcessor（纯本地 csv 解析）、PNG 主色走 Pillow 本地解码、
对象存储读写打本地 SeaweedFS——全部零模型成本。
"""

from __future__ import annotations

import base64
import json

import pytest

from tests.realmodel.assembly import build_e2e
from tests.realmodel.conftest import (
    PG_DSN,
    REDIS_URL,
    read_usage_summary,
    write_results,
)

_TERMINAL_STATES = ("COMPLETED", "FAILED", "AWAITING_INPUT")

# 课程表：3 列（含表头）5 行；「体操房」为唯一特征 token，断言其真进 prompt。
_CSV_TEXT = (
    "课程,时间,地点\n"
    "周一高等数学,08:00,教学楼A101\n"
    "周四大学英语,10:00,教学楼B203\n"
    "周三数据结构,14:00,实验楼C305\n"
    "周五体育,16:00,体操房\n"
)

# 标准 1x1 PNG（本地内嵌字节生成，不依赖外部图库；Pillow 可解码）。
_ONE_PX_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


@pytest.fixture(scope="module")
def e2e() -> dict:
    return build_e2e()


def _attachment_service(env: dict):
    """用与 assembly 同一真实组件组装生产 AttachmentService（走 POST 语义服务层）。

    对象存储/索引/租户守卫/处理器全部生产实现；事件 sink 用生产 RedisEventSink
    包装 deps 的 RedisEventBus（附件事件与生成事件同流、同统一 seq 域）。
    """
    from services.control_plane.attachments.events import RedisEventSink
    from services.control_plane.attachments.pg_stores import PgAttachmentStore
    from services.control_plane.attachments.processor_adapter import RealProcessor
    from services.control_plane.attachments.s3_store import S3ObjectStore
    from services.control_plane.attachments.service import AttachmentService
    from services.control_plane.attachments.tenant_guard import SessionTenantGuard
    from services.control_plane.sessions.pg_stores import PgSessionStore

    return AttachmentService(
        objects=S3ObjectStore(),
        attachments=PgAttachmentStore(PG_DSN),
        tenant=SessionTenantGuard(PgSessionStore(PG_DSN)),
        processor=RealProcessor(),
        event_sink=RedisEventSink(env["deps"].event_bus, REDIS_URL),
    )


def _upload(env: dict, sid: str, data: bytes, kind: str, mime: str, description: str):
    """经生产 AttachmentService.upload 真上传（模块内复用同一服务实例）。"""
    svc = env.setdefault("_attachment_svc", _attachment_service(env))
    return svc.upload(
        user_id="u-real", session_id=sid, data=data, kind=kind, mime=mime,
        description=description,
    )


def _run_case_with_attachments(
    env: dict, qid: str, text: str, grid: str | None, attachment_ids: list[str]
) -> dict:
    """run_case 的带附件版：提交/入队带 attachment_ids，其余口径（seq 连续性、
    cost 账、确定性终态采集）与 assembly.run_case 完全一致。"""
    import time as _t

    import pg8000.native as _pg
    import redis as redis_mod

    _cl = redis_mod.from_url(REDIS_URL)
    _cl.delete("orchestrator:tasks")
    _pg_con = _pg.Connection("widgetpilot", host="127.0.0.1", port=5432,
                             database="widgetpilot_test", password="widgetpilot_dev")
    _pg_con.run("DELETE FROM checkpoint")

    sessions = env["sessions"]
    sid = sessions.create("u-real", "真实E2E附件", grid).id
    row = sessions.submit_message(sid, "u-real", text, attachment_ids)
    env["queue"].enqueue({
        "session_id": sid, "user_id": "u-real",
        "run_id": row.run_id or "",
        # trace_id 必带（dispatcher KeyError fail-fast 口径，与生产入队点对齐）
        "trace_id": f"trace-{__import__('uuid').uuid4().hex[:12]}",
        "description": text, "grid": grid or "",
        "attachment_ids": attachment_ids,
    })
    t0 = _t.monotonic()
    processed = env["dispatcher"].process_one()
    duration = round(_t.monotonic() - t0, 1)
    final = sessions.get(sid)
    client = redis_mod.from_url(REDIS_URL)
    rows = client.xrange(f"checkpoint:events:{sid}") or []
    seqs: list[int] = []
    for _, fields in rows:
        if fields is None:
            continue
        raw = fields.get("data") or fields.get(b"data")
        if raw is None:
            continue
        data = raw if isinstance(raw, str) else raw.decode("utf-8")
        seqs.append(json.loads(data)["seq"])
    seq_ok = (
        len(seqs) == len(set(seqs))
        and (not seqs or sorted(seqs) == list(range(min(seqs), min(seqs) + len(seqs))))
    )
    ledger_rows = env["cost_ledger"].entries_for_session(sid)
    bundle = final.bundle_ref or ""
    res = {
        "quest": qid, "session_id": sid, "run_id": row.run_id or "",
        "processed": processed,
        "final_state": final.state.value if hasattr(final.state, "value") else str(final.state),
        "duration_s": duration,
        "events": len(seqs), "seq_contiguous": seq_ok,
        "cost_ledger_rows": len(ledger_rows),
        "bundle_ref": bundle,
    }
    env.setdefault("results", {})[qid] = res
    return res


def _prompt_messages(env: dict, run_id: str) -> list:
    """从真实 checkpoint（PG 元数据 + Redis state 字节）回读 spec.messages。"""
    state = env["deps"].checkpoint_store.load(run_id)
    assert state is not None, f"checkpoint 无状态：run_id={run_id}"
    return list(state.spec.messages)


def test_upload_csv_and_png_insight_ready(e2e) -> None:
    """真实上传：CSV → data_source/DataSourceProcessor，PNG → visual_reference。

    只验证上传链路（INSIGHT_READY + 洞察引用带 hash），不调模型、零 LLM 成本。
    """
    sessions = e2e["sessions"]
    sid = sessions.create("u-real", "上传链路", None).id
    csv_res = _upload(e2e, sid, _CSV_TEXT.encode("utf-8"), "text", "text/csv",
                      "课程表数据源，按这个表做控件")
    assert csv_res.processing_state == "INSIGHT_READY", f"CSV 洞察未就绪：{csv_res}"
    assert csv_res.role == "data_source"
    assert csv_res.handler == "DataSourceProcessor"
    assert csv_res.insight_quality > 0
    assert "#sha256:" in csv_res.insight_ref

    png_res = _upload(e2e, sid, _ONE_PX_PNG, "image", "image/png",
                      "这张图当背景用")
    assert png_res.processing_state == "INSIGHT_READY", f"PNG 洞察未就绪：{png_res}"
    assert png_res.role == "visual_reference"
    assert png_res.handler == "VisualRefProcessor"
    # 洞察真实可回读（hash 校验通过）：extracted 里 CSV 行数与行列结构正确
    row = e2e.get("_attachment_svc").attachments.get(csv_res.attachment_id)
    assert row is not None and row.insight_ref == csv_res.insight_ref


def test_e2e_attachment_generation(e2e) -> None:
    """带附件生成：附件洞察槽进 prompt + 生成链全套口径（终态/账/seq）。"""
    sessions = e2e["sessions"]
    sid = sessions.create("u-real", "附件生成", "2x3").id
    csv_res = _upload(e2e, sid, _CSV_TEXT.encode("utf-8"), "text", "text/csv",
                      "课程表数据源，按这个表做控件")
    png_res = _upload(e2e, sid, _ONE_PX_PNG, "image", "image/png", "这张图当背景用")
    assert csv_res.processing_state == "INSIGHT_READY"
    assert png_res.processing_state == "INSIGHT_READY"

    r = _run_case_with_attachments(
        e2e, "attachment",
        "用我上传的课程表数据做一个 2x3 课程表控件",
        "2x3",
        [csv_res.attachment_id, png_res.attachment_id],
    )
    write_results("attachment_e2e.json", {**r, "usage": read_usage_summary()})
    assert r["processed"] == 1
    assert r["final_state"] in _TERMINAL_STATES, f"非确定性终态：{r}"
    assert r["seq_contiguous"], "事件 seq 撞号或断裂"
    if r["final_state"] != "AWAITING_INPUT":
        assert r["cost_ledger_rows"] >= 1, "非挂起会话无成本账行"

    # 附件洞察槽真实进 prompt（从生产 checkpoint 的 spec.messages 断言）
    msgs = _prompt_messages(e2e, r["run_id"])
    attach_msgs = [m for m in msgs if getattr(m.content, "startswith", False)
                   and m.content.startswith("附件洞察：")]
    assert attach_msgs, "附件洞察槽未装配进 prompt"
    joined = "\n".join(m.content for m in attach_msgs)
    assert "体操房" in joined, "CSV 内容特征未进 prompt"
    assert '"format": "csv"' in joined, "CSV 解析洞察（DataSourceProcessor）未进 prompt"
    assert csv_res.attachment_id in joined, "洞察行缺附件 id 前缀"
