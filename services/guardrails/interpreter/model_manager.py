"""ADR-028 目标9（P2 3.1）：本地模型统一管理器。

懒加载单例 / 失败降级 / 健康探活——**禁各模块自加载**（GLiNER、SLM、未来本地
栈全部经本管理器取实例）。加载失败如实标记不健康，消费方走诚实降级
（LAYER_UNAVAILABLE → 链路跳下一层），不造假实现。
"""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

__all__ = ["LocalModelManager"]

DEFAULT_GLINER_PATH_WIN = "infra/models/gliner/v1"
DEFAULT_GLINER_PATH_POSIX = "/infra/models/gliner/v1"


def default_gliner_path() -> str:
    """GLiNER 权重路径（env 可覆盖；Windows dev 相对路径 / 容器绝对路径）。"""
    import os

    return os.getenv(
        "WIDGETPILOT_GLINER_PATH",
        DEFAULT_GLINER_PATH_WIN if os.name == "nt" else DEFAULT_GLINER_PATH_POSIX,
    )


class LocalModelManager:
    """本地模型懒加载单例管理器（同路径进程内只加载一次）。"""

    def __init__(self) -> None:
        self._instances: dict[str, object] = {}
        self._failed: set[str] = set()
        self._lock = threading.Lock()

    def get(self, path: str) -> object | None:
        """取（或懒加载）模型实例；加载失败返回 None 并标记不健康。"""
        with self._lock:
            if path in self._instances:
                return self._instances[path]
            if path in self._failed:
                return None
            try:
                instance = self._load(path)
            except Exception as exc:  # noqa: BLE001 - 加载失败如实降级
                logger.warning("本地模型加载失败（path=%s）：%s", path, exc)
                self._failed.add(path)
                return None
            self._instances[path] = instance
            return instance

    def _load(self, path: str) -> object:
        """子类/生产实现：按 path 加载模型（onnxruntime session 等）。"""
        raise NotImplementedError("LocalModelManager 是抽象管理器，请用具体后端管理器")

    def health(self, path: str) -> bool:
        """健康探活：实例在且未标记失败。"""
        return path in self._instances and path not in self._failed

    def memory_footprint(self, path: str) -> int:
        """已加载模型内存占用估算（字节；未知返回 0）——内存上限审计用。"""
        instance = self._instances.get(path)
        if instance is None:
            return 0
        return int(getattr(instance, "estimated_bytes", 0) or 0)
