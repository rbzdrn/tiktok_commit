"""RAG 索引服务。

职责：
- 把客服知识、商品知识、导入文档切成 chunk 并向量化；
- 向量写入 SQLite（事实来源）并同步到 Chroma（派生索引）；
- 提供重建、增量更新、删除与在线检索。

设计原则：SQLite 里的 knowledge_chunks 永远完整可读，Chroma 丢了可以重建。
"""
from __future__ import annotations

import hashlib
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from sqlalchemy import select

from config import config
from database.db_manager import db_manager
from database.models import (
    CustomerServiceKnowledge,
    EmbeddingMeta,
    KnowledgeChunk,
    KnowledgeDocument,
    ProductKnowledge,
)
from service.chunker import build_rows_chunks, normalize_text, split_text
from service.document_loader import file_sha256, load_file
from service.embedding_client import EmbeddingClient
from service.vector_store import ChromaVectorStore
from utils.logger_loguru import get_logger

logger = get_logger("IndexService")

PRODUCT = "product"
CUSTOMER_SERVICE = "customer_service"
DOCUMENT = "document"


class IndexService:
    def __init__(self, persist_dir: Optional[str] = None):
        self.persist_dir = persist_dir
        self._embedding: Optional[EmbeddingClient] = None
        self._store: Optional[ChromaVectorStore] = None
        self._components_ready = False
        self._components_lock = threading.RLock()
        self._index_lock = threading.RLock()
        self._queue: "queue.Queue" = queue.Queue()
        self._pending_keys = set()
        self._worker: Optional[threading.Thread] = None

    # ---------------- 组件初始化 ----------------

    @property
    def enabled(self) -> bool:
        return self._ensure_components()

    def _ensure_components(self) -> bool:
        if self._components_ready:
            return True
        with self._components_lock:
            if self._components_ready:
                return True
            embedding = EmbeddingClient.from_config()
            if embedding is None:
                return False

            backend = (config.get("embedding.vector_backend", "auto") or "auto").lower()
            store = None
            if backend in {"auto", "chroma"}:
                candidate = ChromaVectorStore(self.persist_dir)
                if candidate.available:
                    store = candidate
                elif backend == "chroma":
                    logger.warning(f"向量库不可用: {candidate.error or 'unknown'}")
                    return False
                else:
                    logger.info("Chroma 不可用，自动降级为 SQLite + numpy 向量检索")
            elif backend != "numpy":
                logger.warning(f"未知向量库后端 {backend}，降级为 numpy")
                backend = "numpy"

            self._embedding = embedding
            self._store = store
            self._components_ready = True
            logger.info(
                f"向量检索已启用: model={embedding.model_name}, backend={backend if store is None else 'chroma'}"
            )
            return True

    def refresh(self) -> None:
        """配置变更后重新读取 embedding 与向量库。"""
        with self._components_lock:
            self._components_ready = False
            self._embedding = None
            self._store = None

    # ---------------- 后台任务 ----------------

    def submit(self, key: str, func, *args, **kwargs) -> bool:
        """提交后台索引任务；未启用向量检索时直接返回 False。"""
        if not self.enabled:
            return False
        with self._components_lock:
            if key in self._pending_keys:
                return False
            self._pending_keys.add(key)
            self._queue.put((key, func, args, kwargs))
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._run_worker,
                    name="knowledge-indexer",
                    daemon=True,
                )
                self._worker.start()
        return True

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """测试/脚本用：等待队列中的索引任务结束。"""
        if not self._components_ready:
            return True
        deadline = time.time() + (timeout if timeout is not None else 300.0)
        while self._queue.unfinished_tasks > 0 and time.time() < deadline:
            time.sleep(0.05)
        return self._queue.unfinished_tasks == 0

    def _run_worker(self) -> None:
        while True:
            key, func, args, kwargs = self._queue.get()
            try:
                if key != "__sync__":
                    func(*args, **kwargs)
            except Exception as exc:
                logger.warning(
                    f"后台索引任务失败: key={key}, error_type={type(exc).__name__}, error={exc}"
                )
            finally:
                with self._components_lock:
                    self._pending_keys.discard(key)
                self._queue.task_done()

    # ---------------- 重建 ----------------

    def rebuild_shop(self, db_shop_id: int) -> int:
        """从业务表重建整个店铺索引，返回写入的 chunk 数。"""
        if not self._ensure_components():
            return 0
        with self._index_lock:
            with db_manager.Session() as session:
                products = list(
                    session.scalars(
                        select(ProductKnowledge).where(ProductKnowledge.shop_id == db_shop_id)
                    )
                )
                services = list(
                    session.scalars(
                        select(CustomerServiceKnowledge).where(
                            CustomerServiceKnowledge.shop_id == db_shop_id,
                            CustomerServiceKnowledge.enabled == True,
                        )
                    )
                )
                records = self._build_product_records(products)
                records.extend(self._build_service_records(services))

            if not records:
                logger.info(f"店铺无可索引知识: shop_id={db_shop_id}")
                return 0

            texts = [record["text"] for record in records]
            vectors = self._embedding.embed_documents(texts)
            if vectors is None:
                logger.warning(f"建库向量化失败，保留原索引: shop_id={db_shop_id}")
                return 0

            self._replace_source_chunks(
                session_factory=db_manager.Session,
                db_shop_id=db_shop_id,
                source_types=(PRODUCT, CUSTOMER_SERVICE),
                records=records,
                vectors=vectors,
            )

            # 用 SQLite 中该店铺的全部向量重建 Chroma，包含已入库的文档 chunk。
            with db_manager.Session() as session:
                rows = list(
                    session.scalars(
                        select(KnowledgeChunk).where(
                            KnowledgeChunk.shop_id == db_shop_id,
                            KnowledgeChunk.enabled == True,
                            KnowledgeChunk.embedding.is_not(None),
                        )
                    )
                )
            if self._store is not None:
                self._store.reset(db_shop_id)
            self._upsert_rows(db_shop_id, rows)
            self._remember_meta()
            logger.info(f"店铺索引重建完成: shop_id={db_shop_id}, chunks={len(rows)}")
            return len(records)

    # ---------------- 增量 ----------------

    def index_customer_service(self, cs_id: int) -> bool:
        if not self._ensure_components():
            return False
        with self._index_lock:
            with db_manager.Session() as session:
                item = session.get(CustomerServiceKnowledge, cs_id)
                if item is None:
                    return False
                records = [self._service_record(item)] if item.enabled else []
                shop_id = item.shop_id
            return self._index_single(shop_id, CUSTOMER_SERVICE, cs_id, records)

    def index_product(self, product_id: int) -> bool:
        if not self._ensure_components():
            return False
        with self._index_lock:
            with db_manager.Session() as session:
                item = session.get(ProductKnowledge, product_id)
                if item is None:
                    return False
                records = self._product_records(item)
                shop_id = item.shop_id
            return self._index_single(shop_id, PRODUCT, product_id, records)

    def index_product_by_goods(self, db_shop_id: int, goods_id: int) -> bool:
        with db_manager.Session() as session:
            item = session.scalar(
                select(ProductKnowledge).where(
                    ProductKnowledge.shop_id == db_shop_id,
                    ProductKnowledge.goods_id == goods_id,
                )
            )
            if item is None:
                return False
            product_id = item.id
        return self.index_product(product_id)

    def delete_source(self, db_shop_id: int, source_type: str, source_id: int) -> bool:
        with db_manager.Session() as session:
            rows = list(
                session.scalars(
                    select(KnowledgeChunk).where(
                        KnowledgeChunk.shop_id == db_shop_id,
                        KnowledgeChunk.source_type == source_type,
                        KnowledgeChunk.source_id == source_id,
                    )
                )
            )
            uids = [row.uid for row in rows]
            for row in rows:
                session.delete(row)
            session.commit()

        if uids and self._ensure_components() and self._store is not None:
            self._store.delete(db_shop_id, uids)
        return True

    def delete_uids(self, db_shop_id: int, uids: Sequence[str]) -> bool:
        """仅删除向量库中的 uid（SQLite 已由 KnowledgeService 清理）。"""
        if not uids or not self._ensure_components() or self._store is None:
            return True
        return self._store.delete(db_shop_id, list(uids))

    # ---------------- 文档导入 ----------------

    def index_document(self, db_shop_id: int, filepath: str) -> int:
        """解析一份文档并写入索引；同一文件 hash 不重复导入。"""
        if not self._ensure_components():
            return 0
        path = Path(filepath)
        digest = file_sha256(str(path))

        with db_manager.Session() as session:
            existing = session.scalar(
                select(KnowledgeDocument).where(
                    KnowledgeDocument.shop_id == db_shop_id,
                    KnowledgeDocument.file_hash == digest,
                )
            )
            if existing is not None and existing.status == "indexed":
                logger.info(f"文档已导入，跳过: {path.name}")
                return 0
            document = existing or KnowledgeDocument(
                shop_id=db_shop_id,
                filename=path.name,
                file_type=path.suffix.lower().lstrip("."),
                file_hash=digest,
                status="pending",
            )
            if existing is None:
                session.add(document)
                session.commit()
            document_id = document.id

        try:
            loaded = load_file(str(path))
            texts: List[str] = []
            for section in loaded.sections:
                prefix = section.heading_path.strip()
                if section.page:
                    prefix = f"{prefix} 第{section.page}页".strip()
                for chunk in split_text(section.text, 400, 60, prefix or None):
                    texts.append(chunk)
            if not texts:
                raise ValueError("文档没有可索引的文本")

            vectors = self._embedding.embed_documents(texts)
            if vectors is None:
                raise ValueError("embedding 调用失败")

            with self._index_lock:
                with db_manager.Session() as session:
                    document = session.get(KnowledgeDocument, document_id)
                    document.status = "indexing"
                    session.commit()

                self._replace_source_chunks(
                    session_factory=db_manager.Session,
                    db_shop_id=db_shop_id,
                    source_types=(DOCUMENT,),
                    records=[
                        {
                            "uid": f"{DOCUMENT}:{document_id}:{index}",
                            "source_type": DOCUMENT,
                            "source_id": document_id,
                            "chunk_index": index,
                            "text": text,
                            "text_hash": _sha256(text),
                            "token_count": len(text),
                        }
                        for index, text in enumerate(texts)
                    ],
                    vectors=vectors,
                    source_id=document_id,
                )

                with db_manager.Session() as session:
                    document = session.get(KnowledgeDocument, document_id)
                    document.status = "indexed"
                    document.chunk_count = len(texts)
                    session.commit()

                with db_manager.Session() as session:
                    rows = list(
                        session.scalars(
                            select(KnowledgeChunk).where(
                                KnowledgeChunk.shop_id == db_shop_id,
                                KnowledgeChunk.source_type == DOCUMENT,
                                KnowledgeChunk.source_id == document_id,
                            )
                        )
                    )
                self._upsert_rows(db_shop_id, rows)
            return len(texts)
        except Exception as exc:
            logger.warning(
                f"文档索引失败: file={path.name}, error_type={type(exc).__name__}, error={exc}"
            )
            with db_manager.Session() as session:
                document = session.get(KnowledgeDocument, document_id)
                if document is not None:
                    document.status = "failed"
                    document.error = f"{type(exc).__name__}: {exc}"
                    session.commit()
            return 0

    # ---------------- 检索 ----------------

    def search(
        self,
        db_shop_id: int,
        query: str,
        top_k: Optional[int] = None,
        min_score: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """向量召回，返回带 chunk 文本与来源信息的结果列表。"""
        if not self._ensure_components():
            return []
        top_k = int(top_k or config.get("embedding.top_k", 5) or 5)
        min_score = float(
            min_score if min_score is not None else config.get("embedding.min_score", 0.35)
        )

        vector = self._embedding.embed_query(query)
        if vector is None:
            return []

        if self._store is None:
            return self._numpy_search(db_shop_id, vector, top_k, min_score)

        hits = [hit for hit in self._store.query(db_shop_id, vector, top_k) if hit["score"] >= min_score]
        if not hits:
            return []

        uids = [hit["uid"] for hit in hits]
        with db_manager.Session() as session:
            rows = list(
                session.scalars(
                    select(KnowledgeChunk).where(
                        KnowledgeChunk.shop_id == db_shop_id,
                        KnowledgeChunk.uid.in_(uids),
                        KnowledgeChunk.enabled == True,
                    )
                )
            )
        by_uid = {row.uid: row for row in rows}

        results: List[Dict[str, Any]] = []
        for hit in hits:
            row = by_uid.get(hit["uid"])
            if row is None:
                continue
            results.append(
                {
                    "uid": row.uid,
                    "source_type": row.source_type,
                    "source_id": row.source_id,
                    "text": row.text,
                    "score": hit["score"],
                }
            )
        return results

    def _numpy_search(
        self,
        db_shop_id: int,
        vector: Sequence[float],
        top_k: int,
        min_score: float,
    ) -> List[Dict[str, Any]]:
        """无 Chroma 时的本地向量检索：直接读 SQLite 的向量 BLOB 做余弦计算。"""
        with db_manager.Session() as session:
            rows = list(
                session.scalars(
                    select(KnowledgeChunk).where(
                        KnowledgeChunk.shop_id == db_shop_id,
                        KnowledgeChunk.enabled == True,
                        KnowledgeChunk.embedding.is_not(None),
                    )
                )
            )
        if not rows:
            return []

        try:
            matrix = np.vstack([np.frombuffer(row.embedding, dtype=np.float32) for row in rows])
            query_vector = np.asarray(list(vector), dtype=np.float32)
        except ValueError:
            logger.warning(f"向量维度不一致，无法检索: shop_id={db_shop_id}")
            return []

        if matrix.shape[1] != query_vector.shape[0]:
            logger.error(
                f"查询向量维度不匹配: index={matrix.shape[1]}, query={query_vector.shape[0]}；"
                "请重建索引或检查 embedding 配置"
            )
            return []

        matrix_norm = matrix / (np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-12)
        query_norm = query_vector / (np.linalg.norm(query_vector) + 1e-12)
        scores = matrix_norm @ query_norm
        order = np.argsort(-scores)[: max(1, int(top_k))]

        results: List[Dict[str, Any]] = []
        for index in order:
            score = float(scores[int(index)])
            if score < min_score:
                continue
            row = rows[int(index)]
            results.append(
                {
                    "uid": row.uid,
                    "source_type": row.source_type,
                    "source_id": row.source_id,
                    "text": row.text,
                    "score": score,
                }
            )
        return results

    # ---------------- 内部构建 ----------------

    def _index_single(
        self,
        db_shop_id: int,
        source_type: str,
        source_id: int,
        records: List[Dict[str, Any]],
    ) -> bool:
        if not records:
            self.delete_source(db_shop_id, source_type, source_id)
            return True
        with db_manager.Session() as session:
            old_uids = list(
                session.scalars(
                    select(KnowledgeChunk.uid).where(
                        KnowledgeChunk.shop_id == db_shop_id,
                        KnowledgeChunk.source_type == source_type,
                        KnowledgeChunk.source_id == source_id,
                    )
                )
            )
        vectors = self._embedding.embed_documents([record["text"] for record in records])
        if vectors is None:
            return False
        self._replace_source_chunks(
            session_factory=db_manager.Session,
            db_shop_id=db_shop_id,
            source_types=(source_type,),
            records=records,
            vectors=vectors,
            source_id=source_id,
        )
        with db_manager.Session() as session:
            rows = list(
                session.scalars(
                    select(KnowledgeChunk).where(
                        KnowledgeChunk.shop_id == db_shop_id,
                        KnowledgeChunk.uid.in_([record["uid"] for record in records]),
                    )
                )
            )
        if self._store is not None:
            stale_uids = set(old_uids) | {record["uid"] for record in records}
            self._store.delete(db_shop_id, list(stale_uids))
        self._upsert_rows(db_shop_id, rows)
        self._remember_meta()
        return True

    def _replace_source_chunks(
        self,
        session_factory,
        db_shop_id: int,
        source_types: Sequence[str],
        records: Sequence[Dict[str, Any]],
        vectors: Sequence[Sequence[float]],
        source_id: Optional[int] = None,
    ) -> None:
        with session_factory() as session:
            query = select(KnowledgeChunk).where(
                KnowledgeChunk.shop_id == db_shop_id,
                KnowledgeChunk.source_type.in_(list(source_types)),
            )
            if source_id is not None:
                query = query.where(KnowledgeChunk.source_id == source_id)
            for old in session.scalars(query):
                session.delete(old)
            session.flush()

            for record, vector in zip(records, vectors):
                session.add(
                    KnowledgeChunk(
                        uid=record["uid"],
                        shop_id=db_shop_id,
                        source_type=record["source_type"],
                        source_id=record["source_id"],
                        chunk_index=record["chunk_index"],
                        text=record["text"],
                        text_hash=record["text_hash"],
                        token_count=record["token_count"],
                        embedding=_pack_vector(vector),
                        embedding_model=self._embedding.model_name,
                        embedding_dim=len(vector),
                        enabled=True,
                    )
                )
            session.commit()

    def _upsert_rows(self, db_shop_id: int, rows: Sequence[KnowledgeChunk]) -> None:
        if self._store is None:
            return
        ids, texts, metadatas, vectors = [], [], [], []
        for row in rows:
            if row.embedding is None:
                continue
            ids.append(row.uid)
            texts.append(row.text)
            metadatas.append(
                {
                    "source_type": row.source_type,
                    "source_id": row.source_id,
                    "shop_id": row.shop_id,
                    "enabled": bool(row.enabled),
                }
            )
            vectors.append(_unpack_vector(row.embedding))
        if ids:
            self._store.upsert(db_shop_id, ids, texts, metadatas, vectors)

    def _remember_meta(self) -> None:
        dim = int(self._embedding.dim or 0)
        if not dim:
            return
        with db_manager.Session() as session:
            meta = session.scalar(
                select(EmbeddingMeta).where(EmbeddingMeta.model_name == self._embedding.model_name)
            )
            if meta is None:
                session.add(
                    EmbeddingMeta(
                        model_name=self._embedding.model_name,
                        dim=dim,
                        normalized=True,
                        updated_at=datetime.now(),
                    )
                )
            else:
                meta.dim = dim
                meta.updated_at = datetime.now()
            session.commit()

    def _build_product_records(self, products: Sequence[ProductKnowledge]) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        for product in products:
            records.extend(self._product_records(product))
        return records

    def _build_service_records(self, services: Sequence[CustomerServiceKnowledge]) -> List[Dict[str, Any]]:
        return [self._service_record(item) for item in services]

    def _service_record(self, item: CustomerServiceKnowledge) -> Dict[str, Any]:
        parts = [item.title]
        if item.tags:
            parts.append(f"标签: {item.tags}")
        parts.append(item.content)
        text = normalize_text("\n".join(part for part in parts if part))
        return {
            "uid": f"{CUSTOMER_SERVICE}:{item.id}:0",
            "source_type": CUSTOMER_SERVICE,
            "source_id": item.id,
            "chunk_index": 0,
            "text": text,
            "text_hash": _sha256(text),
            "token_count": len(text),
        }

    def _product_records(self, item: ProductKnowledge) -> List[Dict[str, Any]]:
        parts = [f"商品: {item.goods_name}"]
        if item.price:
            parts.append(f"价格: {item.price}")
        if item.specifications:
            parts.append(f"规格: {item.specifications}")
        if item.extracted_content:
            parts.append(item.extracted_content)
        text = normalize_text("\n".join(parts))
        prefix = f"【商品】{item.goods_name}"
        chunks = split_text(text, 400, 60, prefix) or [text]
        return [
            {
                "uid": f"{PRODUCT}:{item.id}:{index}",
                "source_type": PRODUCT,
                "source_id": item.id,
                "chunk_index": index,
                "text": chunk,
                "text_hash": _sha256(chunk),
                "token_count": len(chunk),
            }
            for index, chunk in enumerate(chunks)
        ]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _pack_vector(vector: Sequence[float]) -> bytes:
    return np.asarray(list(vector), dtype=np.float32).tobytes()


def _unpack_vector(blob: bytes) -> List[float]:
    return np.frombuffer(blob, dtype=np.float32).tolist()


_index_service: Optional[IndexService] = None
_index_lock = threading.RLock()


def get_index_service() -> IndexService:
    global _index_service
    with _index_lock:
        if _index_service is None:
            _index_service = IndexService()
        return _index_service
