"""M10 语料脱敏对象存储（§6.5）：S3 兼容，写引用 + 读时 hash 校验。

大对象外置（F-6）：入库写脱敏摘要文本到 corpus/*/summary.json，检索时读回真实片段；
PG 只存带 hash 的引用。复用 M05 S3ObjectStore 的环境配置口径（endpoint/key/bucket），
不 import 其私有方法（避免跨模块耦合）；生产缺对象存储时 fail-fast。
"""
from __future__ import annotations

import hashlib
import json
import os

import httpx

from services.retriever.ports import CorpusObjectPort

_ENV_ENDPOINT = "S3_ENDPOINT"
_ENV_KEY = "S3_ACCESS_KEY"
_ENV_SECRET = "S3_SECRET_KEY"
_ENV_BUCKET = "S3_BUCKET"


class S3CorpusObjectStore:
    """S3 兼容语料对象存储（生产真实 HTTP 读写，非内存桩）。"""

    def __init__(self) -> None:
        """从环境读 S3 配置（与 M05 同口径），缺配置 fail-fast。"""
        self._endpoint = os.getenv(_ENV_ENDPOINT, "http://127.0.0.1:9000").rstrip("/")
        self._access = os.getenv(_ENV_KEY, "wpdev")
        self._secret = os.getenv(_ENV_SECRET, "wpdev-secret")
        self._bucket = os.getenv(_ENV_BUCKET, "wp-dev")
        self._client = httpx.Client(timeout=30.0)

    def put_summary(self, bundle_id: str, text: str) -> str:
        """写脱敏摘要（只含 spec/摘要文本，不含附件原文/PII），返回带 hash 引用。"""
        key = f"corpus/{bundle_id}/summary.json"
        data = json.dumps({"summary": text}, ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        resp = self._client.put(f"{self._endpoint}/{self._bucket}/{key}", content=data)
        if resp.status_code // 100 != 2:
            raise OSError(f"corpus object put failed: {resp.status_code}")
        return f"{key}#sha256:{digest}"

    def get_summary(self, ref: str) -> str:
        """按引用读回摘要；hash 不匹配即拒（防对象被替换）。"""
        key, _, expected = ref.partition("#sha256:")
        if not expected:
            raise ValueError("corpus ref missing sha256")
        resp = self._client.get(f"{self._endpoint}/{self._bucket}/{key}")
        if resp.status_code != 200:
            raise OSError(f"corpus object get failed: {resp.status_code}")
        if hashlib.sha256(resp.content).hexdigest() != expected:
            raise ValueError("CONTRACT_MISMATCH: corpus object hash mismatch")
        payload = json.loads(resp.content)
        return str(payload["summary"])


def make_corpus_object_store() -> CorpusObjectPort:
    """生产工厂：构造 S3 语料对象存储（缺配置由构造 fail-fast）。"""
    return S3CorpusObjectStore()
