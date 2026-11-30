"""GLiNER 专用管理器（LocalModelManager 具体实现：_build_session 绑定）。"""
from __future__ import annotations

from services.guardrails.interpreter.gliner_backend import _build_session
from services.guardrails.interpreter.model_manager import LocalModelManager

__all__ = ["GlinerManager"]


class GlinerManager(LocalModelManager):
    """GLiNER 权重管理器（懒加载 ONNX session，失败标记不健康）。"""

    def _load(self, path: str) -> object:
        return _build_session(path)
