"""ADR-008 S2 SSE 实时 tail 测试：XREAD BLOCK 回放/tail 衔接、心跳、背压。

C06/C07/C08：连接建立后新事件 <1s 可达；Last-Event-ID 续传无重漏；游标超窗不报错。
"""
from __future__ import annotations

from services.control_plane.sessions.sse import RedisEventTail
from tests.support.adr008 import FakeRedisStreams


def test_c06_tail_reads_new_events():
    """XREAD BLOCK 读到新事件（Fake 表示 Redis 客户端契约）。"""
    fake = FakeRedisStreams()
    tail = RedisEventTail(fake)
    fake.enqueue("checkpoint:events:s1", "1-0", {"data": '{"seq":1,"kind":"plan","payload":"x"}'})
    batch = tail.tail("0", "s1", timeout_ms=100)
    assert len(batch) == 1
    stream_id, event = batch[0]
    assert stream_id == "1-0"
    assert event["seq"] == 1
    assert event["kind"] == "plan"


def test_c07_tail_resumes_from_stream_id():
    """以 stream id 续传，不重复已读帧。"""
    fake = FakeRedisStreams()
    tail = RedisEventTail(fake)
    fake.enqueue("checkpoint:events:s1", "1-0", {"data": '{"seq":1,"kind":"plan","payload":"x"}'})
    first = tail.tail("0", "s1", timeout_ms=100)
    assert first[0][0] == "1-0"
    fake.enqueue("checkpoint:events:s1", "2-0", {"data": '{"seq":2,"kind":"reasoning","payload":{}}'})
    second = tail.tail("1-0", "s1", timeout_ms=100)
    assert [sid for sid, _ in second] == ["2-0"]


def test_c08_tail_empty_on_timeout():
    """超时无新事件返回空列表（心跳由端点帧生成器发送）。"""
    fake = FakeRedisStreams()
    tail = RedisEventTail(fake)
    assert tail.tail("$", "s1", timeout_ms=50) == []


def test_tail_skips_bad_frames():
    """坏帧/未知 kind 跳过（前端按未知 kind 忽略）；不抛异常中断流。"""
    fake = FakeRedisStreams()
    tail = RedisEventTail(fake)
    fake.enqueue("checkpoint:events:s1", "1-0", {"data": "not json"})
    fake.enqueue("checkpoint:events:s1", "2-0", {"data": '{"seq":2,"kind":"plan","payload":"ok"}'})
    batch = tail.tail("0", "s1", timeout_ms=100)
    assert len(batch) == 1
    assert batch[0][1]["seq"] == 2
