"""M10 版本化索引快照（§3.4 D）：内容寻址的 retrieval_snapshot。

同一候选集 + 版本元数据 → 同一 64 位 sha256；任何一维变化即换快照。
快照只读、不可原地改，保证「同 retrieval_snapshot 两次检索结果一致」（I5）。
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence


def freeze_snapshot(
    candidate_ids: Sequence[str], versions: Mapping[str, str]
) -> str:
    """固化索引快照标识（内容寻址）。

    Args:
        candidate_ids: 参与本次检索的候选 id（顺序即排序，进哈希）。
        versions: 索引/embedding/BM25/rerank 版本映射（键排序保证确定性）。

    Returns:
        64 位 sha256 十六进制摘要（retrieval_snapshot 值）。
    """
    payload = {
        "candidates": list(candidate_ids),
        "versions": dict(sorted(versions.items())),
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
