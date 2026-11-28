"""五件套之一：QueueClient——Redis Streams 任务队列封装（消费/ACK/死信/重投）。

自 dispatcher.py 原地拆出（§4.2-A），职责不变：XADD 入队 +
XREADGROUP/XAUTOCLAIM 消费 + 成功 ACK + PEL 重投 + 死信。任务字段编解码见
dispatch/fields.py。
"""

from __future__ import annotations

import json
from typing import cast

import redis

from services.orchestrator.dispatch.fields import (
    _CLAIM_IDLE_MS,
    _CONSUMER,
    _DEAD_LETTER_SUFFIX,
    _DEFAULT_BLOCK_MS,
    _FIELD_MSG_ID,
    _FIELD_RETRIES,
    _GROUP,
    _TASK_FIELDS,
    Task,
    decode_message,
    task_str,
)


class RedisTaskQueue:
    """Redis Streams 任务队列：XADD 入队 + XREADGROUP/XAUTOCLAIM 消费 + 成功 ACK。"""

    def __init__(
        self,
        redis_url: str,
        key: str,
        consumer: str = _CONSUMER,
    ) -> None:
        """注入 Redis URL、Stream key 与消费者标识。

        Args:
            redis_url: Redis 连接串。
            key: Stream 键名（按部署隔离）。
            consumer: consumer group 内的消费者名（多 worker 各不同）。
        """
        self._redis_url = redis_url
        self._key = key
        self._consumer = consumer
        self._client: redis.Redis | None = None

    def _conn(self) -> redis.Redis:
        """惰性创建同步 Redis 客户端。"""
        if self._client is None:
            self._client = redis.from_url(self._redis_url)
        return self._client

    def _ensure_group(self, client: redis.Redis) -> None:
        """确保 consumer group 存在（首次消费时建，已存在则忽略）。"""
        try:
            client.xgroup_create(self._key, _GROUP, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def enqueue(self, task: Task) -> str:
        """把任务写入 Stream（XADD）；清除上次投递的内部字段。

        Args:
            task: 任务载荷（session_id/user_id/run_id/description/grid）。

        Returns:
            Stream 消息 id。
        """
        wire = {k: v for k, v in task.items() if not k.startswith("_")}
        return str(self._conn().xadd(self._key, {_TASK_FIELDS: json.dumps(wire)}))

    def consume(self, batch: int = 1) -> list[Task]:
        """先重投本消费者超时 PEL，再读新消息（至少一次投递）。

        Args:
            batch: 单次最多读取条数。

        Returns:
            任务载荷列表；无待处理任务返回空列表。
        """
        client = self._conn()
        self._ensure_group(client)
        reclaimed = self._reclaim(client, batch)
        if reclaimed:
            return reclaimed
        streams = client.xreadgroup(
            _GROUP,
            self._consumer,
            {self._key: ">"},
            count=batch,
            block=_DEFAULT_BLOCK_MS,
        )
        if not streams:
            return []
        tasks: list[Task] = []
        # redis-py 类型桩把 xreadgroup 的返回收窄成 int，这里按 wire 契约显式断言：
        # [(stream, [(msg_id, fields), ...])]，字段再由 decode_message 解码。
        groups = cast(
            list[
                tuple[
                    bytes | str,
                    list[tuple[str | bytes, dict[bytes | str, bytes | str]]],
                ]
            ],
            streams,
        )
        for _stream, messages in groups:
            for msg_id, fields in messages:
                tasks.append(decode_message(msg_id, fields))
        return tasks

    def _reclaim(self, client: redis.Redis, batch: int) -> list[Task]:
        """XAUTOCLAIM 认领超时 PEL，带递增计数重新入队后 ACK 旧消息。

        Stream 消息不可变，重试计数必须随「新入队消息」持久化才能跨轮次累计
        （复审 B2：仅在内存 task 上递增会每轮从 0 重置，死信永不触发）。
        重新入队后返回空列表，由 consume 的正常 ``>`` 路径读到新消息。

        Args:
            client: Redis 客户端。
            batch: 最多认领条数。

        Returns:
            永远返回空列表（重投的消息已重新入队，走正常读取）。
        """
        try:
            _next, claimed, _deleted = client.xautoclaim(
                self._key,
                _GROUP,
                self._consumer,
                min_idle_time=_CLAIM_IDLE_MS,
                start_id="0-0",
                count=batch,
            )
        except redis.ResponseError:
            return []  # 老版本 Redis 无 XAUTOCLAIM：退化为只读新消息
        for msg_id, fields in claimed:
            task = decode_message(msg_id, fields)
            retries = int(task_str(task.get(_FIELD_RETRIES, "0")) or "0") + 1
            task[_FIELD_RETRIES] = str(retries)
            task.pop(_FIELD_MSG_ID, None)  # 新消息会分配新 msg_id
            self.enqueue(task)
            self._conn().xack(self._key, _GROUP, msg_id)  # ACK 旧消息，PEL 不残留
        return []

    def ack(self, task: Task) -> None:
        """确认任务成功处理（XACK）。

        Args:
            task: consume 返回的任务（含内部 _msg_id）。
        """
        msg_id = task_str(task.get(_FIELD_MSG_ID)) or None
        if msg_id:
            self._conn().xack(self._key, _GROUP, msg_id)

    def dead_letter(self, task: Task) -> None:
        """重试用尽后写死信 Stream 并 ACK 原消息（人工介入入口）。

        Args:
            task: 失败任务。
        """
        self._conn().xadd(
            self._key + _DEAD_LETTER_SUFFIX,
            {
                _TASK_FIELDS: json.dumps(
                    {k: v for k, v in task.items() if not k.startswith("_")}
                )
            },
        )
        self.ack(task)

    def replay_expired(self, tasks: list[Task]) -> int:
        """把恢复扫描得到的完整任务重新入队（worker 反查 session 后调用）。

        Args:
            tasks: 每条含 session_id/user_id/run_id 的完整任务。

        Returns:
            重新入队条数。
        """
        for task in tasks:
            self.enqueue(task)
        return len(tasks)
