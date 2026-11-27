"""本地模型权重加载与诚信校验（podman 只读卷挂载）。

权重不进 git：infra/models/slot-tagger/<version>/{model.onnx,tokenizer.json,
samples.json,manifest.json}（ADR-022：labels.json 改为 samples.json，embedding-kNN
样本库）。
缺文件 / sha256 不符 / manifest 缺字段 → fail-fast（ValueError），不静默降级。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from services.guardrails.interpreter.types import WeightsManifest

_MODEL_FILE = "model.onnx"
_TOKENIZER_FILE = "tokenizer.json"
_SAMPLES_FILE = "samples.json"
_MANIFEST_FILE = "manifest.json"
_REQUIRED_FIELDS = ("version", "sha256", "sample_count")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_weights(path: str, *, expect_sha256: str | None = None) -> WeightsManifest:
    """校验并返回 manifest；任何不一致都抛 ValueError（fail-closed）。"""
    root = Path(path)
    model = root / _MODEL_FILE
    manifest_file = root / _MANIFEST_FILE
    if not model.is_file() or not manifest_file.is_file():
        raise ValueError(f"本地模型权重缺失：{path}（需 {_MODEL_FILE} + {_MANIFEST_FILE}）")

    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not all(k in raw for k in _REQUIRED_FIELDS):
        raise ValueError(f"manifest 字段不全：{manifest_file}")
    manifest = WeightsManifest(
        version=str(raw["version"]),
        sha256=str(raw["sha256"]),
        sample_count=int(raw["sample_count"]),
        tokenizer_sha256=str(raw.get("tokenizer_sha256", "")),
        samples_sha256=str(raw.get("samples_sha256", "")),
        intent_families=tuple(raw.get("intent_families", ())),
        license=str(raw.get("license", "")),
    )
    actual = _sha256(model.read_bytes())
    expected = expect_sha256 or manifest.sha256
    if actual != expected:
        raise ValueError(f"权重 sha256 不符：manifest={expected} actual={actual}")

    # ADR-022：tokenizer.json + samples.json 同样进 sha256 诚信校验（manifest
    # 提供了 hash 才校验；缺 hash 视为旧版 manifest，样本数仍须核对）。
    tokenizer = root / _TOKENIZER_FILE
    samples = root / _SAMPLES_FILE
    if not tokenizer.is_file() or not samples.is_file():
        raise ValueError(
            f"本地模型权重缺失：{path}（需 {_TOKENIZER_FILE} + {_SAMPLES_FILE}）"
        )
    if manifest.tokenizer_sha256 and _sha256(tokenizer.read_bytes()) != manifest.tokenizer_sha256:
        raise ValueError("tokenizer.json sha256 与 manifest 不符")
    if manifest.samples_sha256 and _sha256(samples.read_bytes()) != manifest.samples_sha256:
        raise ValueError("samples.json sha256 与 manifest 不符")
    samples_payload = json.loads(samples.read_text(encoding="utf-8"))
    loaded = samples_payload.get("samples") if isinstance(samples_payload, dict) else None
    if not isinstance(loaded, list) or len(loaded) != manifest.sample_count:
        raise ValueError(
            f"样本数不符：manifest={manifest.sample_count} actual="
            f"{len(loaded) if isinstance(loaded, list) else 'non-list'}"
        )
    return manifest


def load_knn_samples(path: str) -> list[dict]:
    """读取并校验 kNN 样本库（ADR-022）：每条含 id/text/intent/slots。

    slots 只允许 grid/host/data 三个键（channel/compiler 消费面），值必须非空
    字符串；结构不符 fail-fast（权重卷是只读挂载，坏数据必须在加载期暴露）。
    """
    samples_file = Path(path) / _SAMPLES_FILE
    payload = json.loads(samples_file.read_text(encoding="utf-8"))
    rows = payload.get("samples") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"kNN 样本库为空或结构不符：{samples_file}")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str) \
                or not isinstance(row.get("intent"), str) or not row["intent"]:
            raise ValueError(f"kNN 样本结构不符（需 id/text/intent/slots）：{row!r}")
        slots = row.get("slots")
        if not isinstance(slots, dict):
            # 数据形状错误按 ValueError fail-closed（与 load_weights 同口径，
            # 调用方统一按"权重不可用"降级）
            raise ValueError(f"kNN 样本 slots 缺失：{row.get('id')!r}")  # noqa: TRY004
        for key, value in slots.items():
            if key not in ("grid", "host", "data") or not isinstance(value, str) or not value:
                raise ValueError(f"kNN 样本槽位非法（{key}={value!r}）：{row.get('id')!r}")
    return rows


__all__ = ["load_knn_samples", "load_weights"]
