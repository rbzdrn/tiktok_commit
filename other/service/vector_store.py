"""Chroma 向量库封装。

Chroma 只是 SQLite 之外的可重建检索缓存：每个店铺一个 collection，
写入时显式传向量，避免使用 Chroma 默认的英文 ONNX embedding。
"""
from __future__ import annotations

import threading
from typing import Dict, List, Optional, Sequence

from utils.logger_loguru import get_logger
from utils.runtime_path import resolve_data_path

logger = get_logger("ChromaVectorStore")

_DEFAULT_PATH = "./temp/chroma"


class ChromaVectorStore:
    def __init__(self, persist_dir: Optional[str] = None):
        self.persist_dir = str(resolve_data_path(persist_dir or _DEFAULT_PATH))
        self._client = None
        self._lock = threading.RLock()
        self._error: Optional[str] = None

    @property
    def available(self) -> bool:
        return self._ensure_client() is not None

    @property
    def error(self) -> Optional[str]:
        return self._error

    def _ensure_client(self):
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is not None:
                return self._client
            try:
                import chromadb
                from chromadb.config import Settings

                self._client = chromadb.PersistentClient(
                    path=self.persist_dir,
                    settings=Settings(anonymized_telemetry=False),
                )
                self._error = None
            except Exception as exc:
                self._error = f"{type(exc).__name__}: {exc}"
                logger.warning(f"Chroma 初始化失败，向量检索将降级: {self._error}")
                return None
        return self._client

    @staticmethod
    def _collection_name(shop_id: int) -> str:
        return f"kb_shop_{int(shop_id)}"

    def _get_collection(self, shop_id: int):
        client = self._ensure_client()
        if client is None:
            return None
        try:
            return client.get_or_create_collection(
                name=self._collection_name(shop_id),
                metadata={"hnsw:space": "cosine"},
            )
        except Exception as exc:
            logger.warning(
                f"获取 Chroma collection 失败: shop_id={shop_id}, "
                f"error_type={type(exc).__name__}, error={exc}"
            )
            return None

    def upsert(
        self,
        shop_id: int,
        ids: Sequence[str],
        texts: Sequence[str],
        metadatas: Sequence[Dict],
        embeddings: Sequence[Sequence[float]],
    ) -> bool:
        if not ids:
            return True
        collection = self._get_collection(shop_id)
        if collection is None:
            return False
        try:
            collection.upsert(
                ids=list(ids),
                documents=list(texts),
                metadatas=[_clean_metadata(item) for item in metadatas],
                embeddings=[[float(value) for value in vector] for vector in embeddings],
            )
            return True
        except Exception as exc:
            logger.warning(
                f"Chroma 写入失败: shop_id={shop_id}, count={len(ids)}, "
                f"error_type={type(exc).__name__}, error={exc}"
            )
            return False

    def delete(self, shop_id: int, ids: Sequence[str]) -> bool:
        if not ids:
            return True
        collection = self._get_collection(shop_id)
        if collection is None:
            return False
        try:
            collection.delete(ids=list(ids))
            return True
        except Exception as exc:
            logger.warning(
                f"Chroma 删除失败: shop_id={shop_id}, count={len(ids)}, "
                f"error_type={type(exc).__name__}, error={exc}"
            )
            return False

    def reset(self, shop_id: int) -> bool:
        """重建前清空该店铺 collection；collection 不存在视为成功。"""
        client = self._ensure_client()
        if client is None:
            return False
        name = self._collection_name(shop_id)
        try:
            client.delete_collection(name=name)
        except Exception:
            # collection 不存在时 Chroma 会抛异常，这里按幂等处理。
            pass
        return self._get_collection(shop_id) is not None

    def query(
        self,
        shop_id: int,
        embedding: Sequence[float],
        top_k: int = 5,
    ) -> List[Dict]:
        collection = self._get_collection(shop_id)
        if collection is None:
            return []
        try:
            count = int(collection.count())
            if count <= 0:
                return []
            n_results = min(max(1, int(top_k)), count)
            response = collection.query(
                query_embeddings=[[float(value) for value in embedding]],
                n_results=n_results,
                include=["metadatas", "documents", "distances"],
            )
        except Exception as exc:
            logger.warning(
                f"Chroma 查询失败: shop_id={shop_id}, "
                f"error_type={type(exc).__name__}, error={exc}"
            )
            return []

        ids = (response.get("ids") or [[]])[0]
        documents = (response.get("documents") or [[]])[0]
        metadatas = (response.get("metadatas") or [[]])[0]
        distances = (response.get("distances") or [[]])[0]

        hits: List[Dict] = []
        for index, uid in enumerate(ids):
            distance = distances[index] if index < len(distances) else 1.0
            hits.append(
                {
                    "uid": uid,
                    "text": documents[index] if index < len(documents) else "",
                    "metadata": metadatas[index] if index < len(metadatas) else {},
                    # cosine 距离转相似度，便于统一阈值
                    "score": 1.0 - float(distance),
                }
            )
        return hits

    def count(self, shop_id: int) -> int:
        collection = self._get_collection(shop_id)
        if collection is None:
            return 0
        try:
            return int(collection.count())
        except Exception:
            return 0


def _clean_metadata(metadata: Dict) -> Dict:
    """Chroma 只接受 str/int/float/bool 元数据。"""
    cleaned = {}
    for key, value in (metadata or {}).items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            cleaned[key] = value
        else:
            cleaned[key] = str(value)
    return cleaned
