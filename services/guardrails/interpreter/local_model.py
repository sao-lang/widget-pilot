"""本地小模型解释层（ADR-022 重设计）：本地 ONNX embedding + 样本库 kNN 槽位迁移。

原 BIO 序列标注设计（ADR-013）权重从未产出；重设计为真神经模型链路：
paraphrase-multilingual-MiniLM-L12-v2 量化 ONNX（attention_mask mean pooling →
L2 归一化）+ 可迁移样本库（infra/models/slot-tagger/v1/samples.json，57 条）
预嵌入。用户描述 embed → 意图族内余弦 top-1（先复用 rule 层 _intent_category
分族，消除跨族意图错迁移）→ 迁移样本槽位结构（grid/host/data）；置信度=相似度，
低于阈值 fallback。**禁止 bigram 假冒**（ADR-013 实测 0.40-0.59 全不达标）。

权重走 podman 只读卷挂载；缺权重/推理失败 fail-safe：logger.warning + 显式
LAYER_UNAVAILABLE，跳过本地层 → 云端，禁止假向量冒充。
注入 weights（带 embed(text)->list[float] 的对象）即可 mock 测试，不依赖真 onnx 文件。
"""
from __future__ import annotations

import logging
import math
import os
import re
import threading

import numpy as np

from packages.contracts.enums import GridSpec
from services.guardrails.interpreter.types import (
    FallbackReason,
    InterpretResult,
    LayerUsed,
    SlotFill,
)

logger = logging.getLogger(__name__)

# 按 path 共享的已加载权重产物（只读；线程安全，见 LocalModelInterpreter docstring）。
_LOAD_LOCK = threading.Lock()
_SHARED_WEIGHTS: dict[str, tuple[OnnxEmbedder, list[dict], np.ndarray]] = {}


def _default_path() -> str:
    """权重路径：env 优先；默认按平台区分（Windows dev 相对路径 / 容器绝对路径）。"""
    env = os.getenv("WIDGETPILOT_SLOT_TAGGER_PATH")
    if env:
        return env
    if os.name == "nt":
        return "infra/models/slot-tagger/v1"
    return "/infra/models/slot-tagger/v1"


class OnnxEmbedder:
    """真实 ONNX embedding（tokenizers + onnxruntime，ADR-022）。"""

    def __init__(self, path: str) -> None:
        import onnxruntime
        from tokenizers import Tokenizer

        root = os.path.join(path, "tokenizer.json"), os.path.join(path, "model.onnx")
        self._tokenizer = Tokenizer.from_file(root[0])
        self._session = onnxruntime.InferenceSession(
            root[1], providers=["CPUExecutionProvider"]
        )
        self._input_names = {i.name for i in self._session.get_inputs()}

    def embed(self, text: str) -> list[float]:
        """单条文本 → L2 归一化向量（attention_mask mean pooling）。"""
        enc = self._tokenizer.encode(text)
        ids = np.array([enc.ids], dtype=np.int64)
        mask = np.array([enc.attention_mask], dtype=np.int64)
        feed: dict[str, np.ndarray] = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self._input_names:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = np.asarray(self._session.run(None, feed)[0])
        m = mask[0][:, None].astype(np.float32)
        pooled = (hidden[0] * m).sum(axis=0) / np.clip(m.sum(axis=0), 1e-9, None)
        norm = float(np.linalg.norm(pooled))
        if not math.isfinite(norm) or norm <= 0.0:
            raise ValueError("embedding degenerate (zero/non-finite norm)")
        return (pooled / norm).tolist()


def _token_in_description(value: str, description: str) -> bool:
    """带边界的 token 匹配（沿旧实现 review S5 纪律）：禁止 `2x2` 命中 `12x20`。"""
    return bool(re.search(
        r"(?<![0-9A-Za-z])" + re.escape(value) + r"(?![0-9A-Za-z])",
        description, re.IGNORECASE,
    ))


class LocalModelInterpreter:
    """本地模型层：只迁移槽位结构、不做安全裁判；输出过 schema/取值域校验。

    意图族由 rule 层 `_intent_category`（纯规则）先行裁定，族内检索——检索库
    不含闲聊/越界样本，缺 intent 的句子不会进本层（Router 分流保证，ADR-022）。

    权重产物（session/样本向量）按 path 模块级共享缓存——channel 每请求构造
    本类实例，无缓存会重复加载 onnx + 预嵌入（秒级浪费）；缓存对象只读，
    InferenceSession.run / Tokenizer.encode 均线程安全。
    """

    def __init__(self, *, weights=None, path: str | None = None,
                 threshold: float = 0.75) -> None:
        # mock 注入点：weights 带 embed(text)->list[float] 与 samples()->list[dict]
        # （自包含样本库，测试不依赖真权重文件）。
        self._weights = weights
        self._path = path if path is not None else _default_path()
        self.threshold = threshold
        self._embedder: OnnxEmbedder | None = None
        self._samples: list[dict] = []
        self._vectors: np.ndarray | None = None
        self._unavailable = False  # 加载失败后永久跳过（warning 一次，不刷屏）

    def _ensure_loaded(self) -> bool:
        if self._weights is not None:
            return True
        if self._unavailable:
            return False
        try:
            with _LOAD_LOCK:
                cached = _SHARED_WEIGHTS.get(self._path)
                if cached is None:
                    from services.guardrails.interpreter.weights import (
                        load_knn_samples,
                        load_weights,
                    )

                    load_weights(self._path)
                    embedder = OnnxEmbedder(self._path)
                    samples = load_knn_samples(self._path)
                    vectors = np.asarray(
                        [embedder.embed(s["text"]) for s in samples], dtype=np.float32
                    )
                    vectors = self._normalize_rows(vectors)
                    cached = (embedder, samples, vectors)
                    _SHARED_WEIGHTS[self._path] = cached
        except Exception as exc:  # noqa: BLE001 - 权重不可用是部署态问题：显式降级
            self._unavailable = True
            logger.warning(
                "本地模型权重不可用（path=%s，%s），跳过 local 层→云端；不回退 bigram",
                self._path, exc,
            )
            return False
        self._embedder, self._samples, self._vectors = cached
        return True

    @staticmethod
    def _normalize_rows(vectors: np.ndarray) -> np.ndarray:
        """样本向量统一 L2 归一化（OnnxEmbedder 已归一，此处对 mock 幂等兜底）。"""
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if not np.isfinite(norms).all() or float(norms.min()) <= 0.0:
            raise ValueError("sample embedding degenerate (zero/non-finite norm)")
        return vectors / norms

    def interpret(self, description: str, attachments=(), fields=None) -> InterpretResult:
        if self._weights is not None:
            embedder = self._weights
            try:
                samples = self._weights.samples()
                vectors = np.asarray(
                    [embedder.embed(s["text"]) for s in samples], dtype=np.float32
                )
                vectors = self._normalize_rows(vectors)
            except Exception as exc:  # noqa: BLE001 - 端点异常降级，不跳过判定
                logger.warning("本地模型推理失败（%s），跳过 local 层", exc)
                return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                       reason=FallbackReason.LAYER_UNAVAILABLE)
        elif self._ensure_loaded():
            embedder = self._embedder
            samples = self._samples
            vectors = self._vectors
            assert embedder is not None and vectors is not None
        else:
            return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                   reason=FallbackReason.LAYER_UNAVAILABLE)
        try:
            query = np.asarray(embedder.embed(description), dtype=np.float32)
        except Exception as exc:  # noqa: BLE001 - 端点异常降级，不跳过判定
            logger.warning("本地模型推理失败（%s），跳过 local 层", exc)
            return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                   reason=FallbackReason.LAYER_UNAVAILABLE)

        # ADR-022：意图族先行（纯规则），族内检索
        from services.guardrails.interpreter.rule import _intent_category

        intent = _intent_category(description)
        idx = [i for i, s in enumerate(samples) if s["intent"] == intent]
        if not idx:
            return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                   reason=FallbackReason.NO_FAMILY)
        norm = float(np.linalg.norm(query))
        if not math.isfinite(norm) or norm <= 0.0:
            return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                   reason=FallbackReason.LOW_CONFIDENCE)
        query = query / norm
        assert vectors is not None
        sims = vectors[idx] @ query
        best = int(np.argmax(sims))
        similarity = float(sims[best])
        if not math.isfinite(similarity) or similarity < self.threshold:
            return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                   reason=FallbackReason.LOW_CONFIDENCE)

        # 槽位迁移：每个槽位值必须以 token 边界出现在用户描述（不臆造），
        # 不出现的槽位丢弃（丢槽不丢整条）；grid 额外过枚举校验。
        sample = samples[idx[best]]
        valid_grids = {g.value for g in GridSpec}
        slots: dict[str, object] = {}
        for key, value in sample["slots"].items():
            if key == "grid" and value not in valid_grids:
                continue
            if not _token_in_description(value, description):
                continue
            slots[key] = value

        # WIDGET_GENERATION 无 grid 不编译（规格缺失交反问，D-6 系统不推断）；
        # MODIFY/CONTINUE 无 grid 允许——channel 的 resolve_target→merge_rework_slots
        # 从目标 bundle 继承（会话无 bundle 则 clarification target 早退）。
        if intent == "WIDGET_GENERATION" and "grid" not in slots:
            return InterpretResult(kind="fallback", layer_used=LayerUsed.LOCAL,
                                   reason=FallbackReason.SCHEMA_MISMATCH)

        fill = SlotFill(
            intent_id=sample["intent"],
            instance_id="local:0",
            slots=slots,
            evidence=(f"local-knn@{sample['id']}:{similarity:.3f}",),
            confidence=similarity,
        )
        return InterpretResult(kind="compiled", instances=(fill,),
                               layer_used=LayerUsed.LOCAL, confidence=similarity)


__all__ = ["LocalModelInterpreter", "OnnxEmbedder"]
