"""GLiNER ONNX 后端：本地槽位实体抽取（ADR-028 目标9 / P2 3.1-3.2）。

onnx-community/gliner_multi（mDeBERTa multilingual，int8 ONNX，CPU 一次前向）；
schema 绑定实体标签（规格/宿主/内容/风格/交互/结构/数据源），无格式幻觉、
零 API 成本、离线可用。推理走统一管理器（懒加载单例），失败降级不造假。

预处理/解码对齐 gliner v0.2.13 ONNX 导出口径（gliner/data_processing/processor.py
+ modeling/base.py + decoding/decoder.py，2026-11-30 对照源码还原）：
- 输入词序列 = [<<ENT>> 标签]* [<<SEP>>] *文本词（is_split_into_words 语义）
- words_mask：prompt 词置 0，文本词 1-indexed（子词后续置 0）
- span_idx = (i, i+w) for i in words for w in 0..max_width-1（span_mask 置无效零）
- 解码 sigmoid>阈值 + flat 贪心去重叠；span 映射回原文经切词偏移
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from onnxruntime import InferenceSession
    from tokenizers import Tokenizer

from services.guardrails.interpreter.model_manager import (
    LocalModelManager,
    default_gliner_path,
)

logger = logging.getLogger(__name__)

__all__ = ["EXTRACT_LABELS", "GLINER_ESTIMATED_BYTES", "GlinerBackend"]

# 标签集校准（ADR-028 目标9 3.6 初版，2026-11-30 金样本对照实测）：
# 7 标签稀释模型注意力（规格 0.59→0）；3 标签（规格/宿主/内容）最稳。
# style/interaction/structure/data_source 槽位仍由规则层与云端 FC 覆盖。
EXTRACT_LABELS: tuple[str, ...] = (
    "规格", "宿主", "内容",
)

GLINER_ESTIMATED_BYTES = 1_200 * 1024 * 1024
"""fp32 ONNX 权重内存占用估算（管理器内存上限审计口径；实测 1.17GB 文件）。"""

_LABEL2SLOT: dict[str, str] = {
    "规格": "grid", "宿主": "host", "内容": "content", "风格": "style",
    "交互": "interaction", "结构": "structure", "数据源": "data_source",
}

_ENT_TOKEN = "<<ENT>>"
_SEP_TOKEN = "<<SEP>>"

# 确定性切词：CJK 单字成词、拉丁/数字连串成词、标点独立（gl_iner 词级 NER 口径，
# 中文按字切是 mDeBERTa 词表的天然粒度；空白忽略）
_SPLIT_RE = re.compile(
    r"[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*|[\u4e00-\u9fff]|[^\s0-9A-Za-z\u4e00-\u9fff]"
)


def _split_words(text: str) -> list[tuple[str, int, int]]:
    """确定性切词：返回 (词, 原文起偏移, 原文终偏移)。"""
    return [(m.group(0), m.start(), m.end()) for m in _SPLIT_RE.finditer(text)]


class _GlinerModel:
    """GLiNER ONNX 推理封装（session + tokenizer + 预处理 + 解码）。"""

    estimated_bytes = GLINER_ESTIMATED_BYTES

    # 具体库类型精确注解替代 object（TYPE_CHECKING 下导入，运行零改动）；构造点传入的就是两者
    def __init__(
        self, session: InferenceSession, tokenizer: Tokenizer, max_width: int,
    ) -> None:
        self.session = session
        self.tokenizer = tokenizer
        self.max_width = max_width

    def extract(self, text: str, labels: list[str]) -> list[dict]:
        """GLiNER 前向 + span 解码：返回 [{label, text, score, start, end}]。"""
        import numpy as np

        words = []
        for label in labels:
            words.extend([_ENT_TOKEN, label])
        words.append(_SEP_TOKEN)
        prompt_length = len(words)
        text_words = _split_words(text)
        words.extend(w for w, _, _ in text_words)
        n_text_words = len(text_words)
        if n_text_words == 0:
            return []

        enc_ids: list[int] = []
        word_ids: list[int | None] = []
        # tokenizers 库不支持列表输入（HF transformers API）；逐词手动编码组装，
        # 对齐 is_split_into_words 语义（每个预分词独立编码，word_ids 逐词标记）。
        cls_id = self.tokenizer.token_to_id("[CLS]")
        sep_id = self.tokenizer.token_to_id("[SEP]")
        if cls_id is None or sep_id is None:
            raise RuntimeError("GLiNER tokenizer 缺 [CLS]/[SEP] 特殊 token")
        enc_ids.append(cls_id)
        word_ids.append(None)
        for wi, word in enumerate(words):
            enc = self.tokenizer.encode(word, add_special_tokens=False)
            for tid in enc.ids:
                enc_ids.append(tid)
                word_ids.append(wi)
        enc_ids.append(sep_id)
        word_ids.append(None)
        ids = enc_ids[:512]
        word_ids = word_ids[:512]
        pad = 512 - len(ids)
        input_ids = ids + [0] * pad
        attention = [1] * len(ids) + [0] * pad

        # words_mask：prompt 词 0；文本词 1-indexed；子词后续 0
        words_mask: list[int] = []
        prev_word_id: int | None = None
        seen_words = 0
        for wid in word_ids:
            if wid is None:
                words_mask.append(0)
            elif wid != prev_word_id:
                if seen_words < prompt_length:
                    words_mask.append(0)
                else:
                    words_mask.append(wid - prompt_length + 1)
                seen_words += 1
            else:
                words_mask.append(0)
            prev_word_id = wid
        words_mask += [0] * pad

        # span_idx/span_mask：L=n_text_words, K=max_width；无效 span 置零
        span_idx: list[list[int]] = []
        span_mask: list[int] = []
        for i in range(n_text_words):
            for w in range(self.max_width):
                span_idx.append([i, i + w])
                span_mask.append(1 if i + w < n_text_words else 0)
        text_lengths = np.array([[n_text_words]], dtype=np.int64)

        feed = {
            "input_ids": np.array([input_ids], dtype=np.int64),
            "attention_mask": np.array([attention], dtype=np.int64),
            "words_mask": np.array([words_mask], dtype=np.int64),
            "text_lengths": text_lengths,
            "span_idx": np.array([span_idx], dtype=np.int64),
            "span_mask": np.array([[bool(m) for m in span_mask]]),
        }
        out = self.session.run(None, feed)
        logits = np.asarray(out[0])
        return self._decode(text, logits, text_words, labels, n_text_words)

    def _decode(
        self, text: str, logits: object, text_words: list[tuple[str, int, int]],
        labels: list[str], n_text_words: int,
    ) -> list[dict]:
        """sigmoid>0.5 + flat 贪心去重叠（gliner SpanDecoder.decode 同款）。"""
        import numpy as np

        arr = np.asarray(logits)
        # 输出形状判别：(B, L, K, C)（L=n_text_words）或 (B, L*K, C) 需 reshape
        if arr.ndim == 4:
            probs = 1.0 / (1.0 + np.exp(-arr[0]))
        elif arr.ndim == 3:
            k = self.max_width
            probs = 1.0 / (1.0 + np.exp(-arr[0].reshape(-1, k, arr.shape[-1])))
        else:
            logger.warning("GLiNER 输出形状异常：%s", arr.shape)
            return []
        spans: list[tuple[int, int, str, float]] = []
        for s in range(min(probs.shape[0], n_text_words)):
            for k in range(probs.shape[1]):
                row = probs[s, k]
                for c in range(probs.shape[2]):
                    score = float(row[c])
                    if score <= 0.5 or s + k >= n_text_words:
                        continue
                    label = labels[c] if c < len(labels) else ""
                    spans.append((s, s + k, label, score))
        # flat 贪心：分数降序，重叠互斥
        spans.sort(key=lambda x: -x[3])
        kept: list[tuple[int, int, str, float]] = []
        for span in spans:
            if any(not (span[1] < b[0] or span[0] > b[1]) for b in kept):
                continue
            kept.append(span)
        entities: list[dict] = []
        for s, e, label, score in sorted(kept, key=lambda x: x[0]):
            start_char = text_words[s][1]
            end_char = text_words[e][2]
            entities.append({
                "label": label,
                "text": text[start_char:end_char],
                "score": score,
                "start": start_char,
                "end": end_char,
            })
        return entities


def _build_session(path: str) -> object:
    """加载 GLiNER ONNX session + tokenizer（tokenizers 库，ADR-022 同栈）。"""
    import json
    import os

    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(os.path.join(path, "tokenizer.json"))
    try:
        import onnxruntime as ort

        # fp32 权重（int8 量化版实测退化：prompt 表示塌缩 cos≈0.9999，
        # 2026-11-30 对照实验确认，弃用）。
        model_file = os.getenv("WIDGETPILOT_GLINER_MODEL_FILE", "model.onnx")
        session = ort.InferenceSession(
            os.path.join(path, "onnx", model_file),
            providers=["CPUExecutionProvider"],
        )
    except Exception as exc:
        raise RuntimeError(f"GLiNER ONNX 加载失败（{path}）: {exc}") from exc
    with open(os.path.join(path, "gliner_config.json"), encoding="utf-8") as fh:
        gliner_config = json.load(fh)
    return _GlinerModel(session, tokenizer, int(gliner_config.get("max_width", 12)))

class GlinerBackend:
    """GLiNER 抽取后端（统一管理器懒加载 + 健康探活）。"""

    def __init__(self, path: str | None = None, manager: LocalModelManager | None = None) -> None:
        self.path = path or default_gliner_path()
        self.manager = manager or _shared_manager()

    def health(self) -> bool:
        """健康探活：触发懒加载后判定（首次调用即加载，失败标记不健康）。"""
        return self.manager.get(self.path) is not None

    def extract(self, text: str, labels: list[str]) -> list[dict]:
        model = self.manager.get(self.path)
        if model is None:
            raise RuntimeError("GLiNER 模型不可用（加载失败/权重缺失）")
        return model.extract(text, list(labels))  # type: ignore[attr-defined]


@lru_cache(maxsize=1)
def _shared_manager() -> LocalModelManager:
    """进程级共享管理器（单例纪律：禁各模块自建）。"""
    from services.guardrails.interpreter.gliner_manager import GlinerManager

    return GlinerManager()
