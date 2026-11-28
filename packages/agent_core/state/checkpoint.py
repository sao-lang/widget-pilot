"""M03 版本化 checkpoint（§11.4 / §4.1 L14/L15；§3.2 增量化改造）。

每个 super-step 同步落盘：rev 单调递增（主键 (run_id, rev)），prev_hash 成链
防篡改，大对象只存引用（对象存储）。hash 链可完整重算校验（I5）。

链定义：row[i].prev_hash = sha256(prev_row.prev_hash + hash(full_state_bytes[i]))，
首行 prev = ""。chain_valid 回读每行 state_ref（delta 行递归重放出全量字节）
重算每一环。

§3.2 增量改造（写放大根治）：
- State 超 DELTA_THRESHOLD_BYTES 且有前驱 → 只落 delta（非消息字段全量 +
  messages 尾部增量 + base_ref），恢复时 base+delta 重放出确定性全量字节；
- 链 hash 仍按**全量语义**计算（重放结果与全量序列化字节一致）——防篡改
  强度不变，delta 只是存储编码；
- hashes() 只取末行链值（PG 有 prev_hash 列冗余，全链查询是 O(n) 写放大源）；
- rows 查询按 run_id 过滤（不再全库加载）。
"""
from __future__ import annotations

import hashlib
import json
from typing import Protocol, TypedDict, cast

from packages.agent_core.injection import CheckpointStore, ObjectStore
from packages.agent_core.types import CheckpointNode, State

DELTA_THRESHOLD_BYTES: int = 32_000
"""State 全量序列化超过该阈值且存在前驱时，落 delta 而非全量（写放大分界）。"""


class CheckpointRow(TypedDict):
    """checkpoint 表的一行（确定键）。"""

    rev: int
    """版本号（主键 part）。"""
    node: CheckpointNode
    """落盘节点（触发落盘的判定分支或 FINAL 收尾；规则 5 用枚举）。"""
    state_ref: str
    """状态大对象的存储引用。"""
    prev_hash: str
    """链上前一行的链值（sha256(prev + state_hash)；首行空串）。"""


# 注：extra 属性（objects / states / rows / rows_for）在测试替身上存在，生产实现
# 可能不同；用 Protocol 组合声明后经 cast 访问，hasattr 守卫保持原行为不变。
class CheckpointStoreExtras(CheckpointStore, Protocol):
    """带测试替身便利属性的 checkpoint 存储（§4.3 注入接口之外的测试便利）。"""

    objects: ObjectStore
    """对象存储（放状态大对象）。"""
    states: dict[str, State]
    """run_id → 最新 State 的便捷缓存。"""
    rows: dict[str, list[CheckpointRow]]
    """run_id → 所有 checkpoint 行的便捷缓存（替身形态；生产用 rows_for）。"""

    def rows_for(self, run_id: str) -> list[CheckpointRow]:
        """按 run_id 过滤的行视图（生产实现走单 run WHERE，不全库加载）。"""
        ...


def serialize_state(state: State) -> bytes:
    """把 State 快照序列化为确定性字节（sort_keys + default=str）。"""
    return json.dumps(state.snapshot(), sort_keys=True, default=str).encode("utf-8")


def decode_state_bytes(objects: ObjectStore, ref: str) -> bytes:
    """按 ref 读回**全量**状态字节；delta 行递归重放 base + 增量（确定性）。

    delta 对象形状：{"kind":"delta","base_ref":..., "base_messages_count":N,
    "snapshot":{除 spec.messages 外的全量快照}, "spec_messages_append":[...]}。
    运行期追加消息（工具结果/拒绝）在 ``spec.messages`` 尾部只增不减——增量
    即超出前驱长度的尾部。重放结果与「全量序列化」字节一致（json sort_keys
    同口径），链 hash 语义不变。
    """
    raw = objects.get(ref)
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError):
        return raw  # 非 JSON（历史全量非本口径写入）原样返回
    if not (isinstance(doc, dict) and doc.get("kind") == "delta"):
        return raw
    base = json.loads(decode_state_bytes(objects, str(doc["base_ref"])).decode("utf-8"))
    merged = dict(doc.get("snapshot", {}))
    spec = dict(merged.get("spec", {}) or {})
    base_spec = base.get("spec", {}) or {}
    base_messages_raw = base_spec.get("messages", [])
    base_messages = [m for m in base_messages_raw] if isinstance(base_messages_raw, list) else []
    append = doc.get("spec_messages_append", [])
    if isinstance(append, list):
        base_messages.extend(append)
    spec["messages"] = base_messages
    merged["spec"] = spec
    return json.dumps(merged, sort_keys=True, default=str).encode("utf-8")


def _latest_state_ref(store: CheckpointStore, run_id: str) -> str | None:
    """取该 run 最新 checkpoint 行的 state_ref（O(1) 查询；无行 None）。"""
    extras = cast(CheckpointStoreExtras, store)
    rows_for = getattr(store, "rows_for", None)
    if callable(rows_for):
        rows = cast("list[CheckpointRow]", rows_for(run_id))
    elif hasattr(store, "rows"):
        rows = extras.rows.get(run_id, [])
    else:
        return None
    if not rows:
        return None
    return str(sorted(rows, key=lambda r: r["rev"])[-1]["state_ref"])


def _encode_state_payload(
    objects: ObjectStore, state: State, prev_ref: str | None
) -> tuple[str, bytes]:
    """写 state 对象：小状态或有界降级 → 全量；大状态且有前驱 → delta。

    Returns:
        (state_ref, full_bytes)——full_bytes 供链 hash 计算（全量语义不变）。
    """
    data = serialize_state(state)
    if len(data) <= DELTA_THRESHOLD_BYTES or prev_ref is None:
        ref = objects.put(f"checkpoint/{state.run_id}/{state.rev}.json", data)
        return ref, data
    # delta：除 spec.messages 外全量 + spec.messages 尾部增量（运行期追加
    # 消息只增不减，增量 = 本轮超出前驱长度的尾部）。
    prev_snapshot = json.loads(decode_state_bytes(objects, prev_ref).decode("utf-8"))
    snapshot = state.snapshot()
    spec = dict(snapshot.get("spec", {}) or {})
    messages_raw = spec.pop("messages", [])
    messages = [m for m in messages_raw] if isinstance(messages_raw, list) else []
    prev_spec = prev_snapshot.get("spec", {}) or {}
    prev_messages = prev_spec.get("messages", [])
    base_count = len(prev_messages) if isinstance(prev_messages, list) else 0
    delta = {
        "kind": "delta",
        "base_ref": prev_ref,
        "base_messages_count": base_count,
        "snapshot": {**snapshot, "spec": spec},
        "spec_messages_append": messages[base_count:],
    }
    payload = json.dumps(delta, sort_keys=True, default=str).encode("utf-8")
    ref = objects.put(f"checkpoint/{state.run_id}/{state.rev}.delta.json", payload)
    return ref, data


def save_checkpoint(store: CheckpointStore, state: State, node: CheckpointNode) -> str:
    """落盘一行 checkpoint；返回该行的链 hash（供下一段复用）。

    §3.2：链值从**单行查询**取末行（不再全链加载）；State 超阈值落 delta。

    store 需具备 objects（FakeObjectStore / 生产对象存储）与 states 便捷属性；
    这两个是 §4.3 注入接口之外的测试便利，生产由 CheckpointStore 实现承载。
    """
    prev_ref = _latest_state_ref(store, state.run_id)
    ref, data = _encode_state_payload(
        cast(CheckpointStoreExtras, store).objects, state, prev_ref
    )
    state_hash = hashlib.sha256(data).hexdigest()
    chain = store.hashes(state.run_id)  # 末行链值（单行查询）
    prev = chain[-1] if chain else ""
    row_hash = hashlib.sha256((prev + state_hash).encode("utf-8")).hexdigest()

    store.save(state.run_id, state.rev, node, ref, row_hash)
    # 便捷缓存（测试替身需要；生产 CheckpointStore.load 从 state_ref 反序列化）
    if hasattr(store, "states"):
        cast(CheckpointStoreExtras, store).states[state.run_id] = state
    return row_hash


def load_checkpoint(store: CheckpointStore, run_id: str) -> State | None:
    """取最新 rev 的 State（delta 行由 object_get 回调透明重放）。"""
    return store.load(run_id)


def chain_valid(store: CheckpointStore, run_id: str) -> bool:
    """重算 hash 链：每行 prev_hash 必须等于 sha256(前行链值 + 内容 hash)。

    delta 行先重放出全量字节再算 hash（与落盘时同口径）；对象引用失效/篡改
    或任一环断裂即校验失败。
    """
    extras = cast(CheckpointStoreExtras, store)
    rows_for = getattr(store, "rows_for", None)
    if callable(rows_for):
        raw_rows = cast("list[CheckpointRow]", rows_for(run_id))
    elif hasattr(store, "rows"):
        raw_rows = extras.rows.get(run_id, [])
    else:
        raw_rows = []
    rows = sorted(raw_rows, key=lambda r: r["rev"])
    if not rows:
        # 没有任何 checkpoint 行，无从校验，直接判失败
        return False
    prev = ""
    objects = extras.objects
    for row in rows:
        # 按 rev 顺序回读每行内容（delta 递归重放），重算 hash 链
        try:
            data = decode_state_bytes(objects, row["state_ref"])
        except Exception:  # noqa: BLE001 - 对象引用失效/篡改 → hash 链校验失败
            return False
        state_hash = hashlib.sha256(data).hexdigest()
        expected = hashlib.sha256((prev + state_hash).encode("utf-8")).hexdigest()
        if row["prev_hash"] != expected:
            # 记录值与重算值不符，说明状态被篡改或落盘不一致
            return False
        prev = row["prev_hash"]
    return True
