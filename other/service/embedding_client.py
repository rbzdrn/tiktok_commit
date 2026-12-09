"""OpenAI 兼容的 embedding 客户端。

独立于聊天模型配置：现有 LLM 能力校验会把 embedding 模型判为不支持，
因此向量化必须走自己的配置段与客户端。
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from typing import List, Optional, Sequence

from config import config
from utils.logger_loguru import get_logger

logger = get_logger("EmbeddingClient")


class EmbeddingClient:
    """批量与单条文本向量化，失败时返回 None 交由调用方降级。"""

    def __init__(
        self,
        model_name: str,
        api_key: str,
        api_base: str,
        dim: int = 0,
        batch_size: int = 32,
        query_timeout: float = 1.5,
        build_timeout: float = 60.0,
    ):
        self.model_name = model_name
        self.api_key = api_key
        self.api_base = api_base
        self.dim = int(dim or 0)
        self.batch_size = max(1, int(batch_size or 32))
        self.query_timeout = float(query_timeout or 1.5)
        self.build_timeout = float(build_timeout or 60.0)
        self._cache: "OrderedDict[str, List[float]]" = OrderedDict()
        self._cache_lock = threading.RLock()
        self._cache_limit = 256

    @classmethod
    def from_config(cls) -> Optional["EmbeddingClient"]:
        """读取配置；未启用或缺少模型名时返回 None，调用方自动降级为关键词检索。"""
        raw = config.get("embedding", {}) or {}
        if not isinstance(raw, dict) or not raw.get("enabled"):
            return None

        model_name = (os.getenv("EMBEDDING_MODEL") or raw.get("model_name") or "").strip()
        if not model_name:
            logger.warning("embedding.enabled=true 但未配置 model_name，向量检索已禁用")
            return None

        api_key = (
            os.getenv("EMBEDDING_API_KEY")
            or raw.get("api_key")
            or config.get("llm.api_key", "")
            or ""
        )
        api_base = (
            os.getenv("EMBEDDING_API_BASE")
            or raw.get("api_base")
            or config.get("llm.api_base", "")
            or ""
        )
        if not api_key:
            logger.warning("embedding 缺少 api_key，向量检索已禁用")
            return None

        return cls(
            model_name=model_name,
            api_key=api_key,
            api_base=api_base,
            dim=raw.get("dim", 0) or 0,
            batch_size=raw.get("batch_size", 32) or 32,
            query_timeout=raw.get("query_timeout", 1.5) or 1.5,
            build_timeout=raw.get("build_timeout", 60.0) or 60.0,
        )

    @property
    def available(self) -> bool:
        return bool(self.model_name and self.api_key)

    def embed_query(self, text: str) -> Optional[List[float]]:
        """在线查询向量，带缓存和短超时。"""
        text = (text or "").strip()
        if not text:
            return None
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return list(cached)

        vectors = self._embed([text], timeout=self.query_timeout)
        if not vectors:
            return None
        vector = vectors[0]
        with self._cache_lock:
            self._cache[key] = list(vector)
            while len(self._cache) > self._cache_limit:
                self._cache.popitem(last=False)
        return vector

    def embed_documents(self, texts: Sequence[str]) -> Optional[List[List[float]]]:
        """离线建库向量化，按 batch_size 分批。"""
        cleaned = [str(text or "") for text in texts]
        if not cleaned:
            return []
        vectors: List[List[float]] = []
        for start in range(0, len(cleaned), self.batch_size):
            batch = cleaned[start:start + self.batch_size]
            batch_vectors = self._embed(batch, timeout=self.build_timeout)
            if batch_vectors is None:
                return None
            vectors.extend(batch_vectors)
        return vectors

    def _embed(self, texts: Sequence[str], timeout: float) -> Optional[List[List[float]]]:
        try:
            from openai import OpenAI

            kwargs = {"api_key": self.api_key, "max_retries": 0, "timeout": timeout}
            if self.api_base:
                kwargs["base_url"] = self.api_base
            client = OpenAI(**kwargs)
            response = client.embeddings.create(
                model=self.model_name,
                input=list(texts),
                timeout=timeout,
            )
            ordered = sorted(response.data, key=lambda item: item.index)
            vectors = [list(item.embedding) for item in ordered]
        except Exception as exc:  # 网络/鉴权/模型下线都统一降级
            logger.warning(
                f"embedding 调用失败: model={self.model_name}, "
                f"error_type={type(exc).__name__}, error={exc}"
            )
            return None

        if len(vectors) != len(texts):
            logger.warning(
                f"embedding 返回数量不匹配: expected={len(texts)}, got={len(vectors)}"
            )
            return None

        actual_dim = len(vectors[0])
        if self.dim and actual_dim != self.dim:
            logger.error(
                f"embedding 维度不匹配: configured={self.dim}, actual={actual_dim}；"
                "请更新 embedding.dim 或重建索引"
            )
            return None
        if not self.dim:
            self.dim = actual_dim
        return vectors
