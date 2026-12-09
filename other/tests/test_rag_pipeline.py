"""RAG 链路单元测试：分块、文档加载、索引与混合检索。"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.knowledge_service import KnowledgeService
from database.models import (
    Base,
    Channel,
    CustomerServiceKnowledge,
    KnowledgeChunk,
    Shop,
)
from service.chunker import split_text
from service.document_loader import load_file
from service.index_service import IndexService


class FakeEmbedding:
    """按关键词返回固定向量，避免测试依赖真实 embedding 接口。"""

    model_name = "fake-embedding"
    dim = 4

    def _vector(self, text):
        if any(word in text for word in ("物流", "快递", "顺丰", "发货")):
            return [1.0, 0.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0, 0.0]

    def embed_documents(self, texts):
        return [self._vector(text) for text in texts]

    def embed_query(self, text):
        return self._vector(text)


class ChunkerTests(unittest.TestCase):
    def test_short_text_is_single_chunk(self):
        self.assertEqual(split_text("短文本"), ["短文本"])

    def test_long_paragraph_is_split_with_overlap(self):
        text = "甲" * 900
        chunks = split_text(text, max_chars=400, overlap=60)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 400 for chunk in chunks))

    def test_prefix_is_added_to_every_chunk(self):
        chunks = split_text("第一段\n\n第二段", max_chars=400, prefix="【售后】")
        self.assertTrue(all(chunk.startswith("【售后】") for chunk in chunks))


class DocumentLoaderTests(unittest.TestCase):
    def test_markdown_keeps_heading_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.md"
            path.write_text("# 售后政策\n\n## 退换货\n\n七天无理由", encoding="utf-8")
            loaded = load_file(str(path))
        self.assertEqual(loaded.file_type, "markdown")
        self.assertTrue(any("售后政策 > 退换货" in section.heading_path for section in loaded.sections))

    def test_txt_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "faq.txt"
            path.write_text("发货时间：当天发出", encoding="utf-8")
            loaded = load_file(str(path))
        self.assertEqual(loaded.file_type, "text")
        self.assertIn("当天发出", loaded.sections[0].text)


class IndexServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        engine = create_engine(f"sqlite:///{Path(self.tmp.name) / 'rag.db'}")
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(bind=engine)
        Base.metadata.create_all(engine)

        with self.sessions() as session:
            channel = Channel(channel_name="douyin")
            session.add(channel)
            session.flush()
            shop = Shop(channel_id=channel.id, shop_id="shop-1", shop_name="测试店")
            session.add(shop)
            session.flush()
            session.add_all(
                [
                    CustomerServiceKnowledge(
                        shop_id=shop.id, title="物流合作", content="顺丰包邮", enabled=True
                    ),
                    CustomerServiceKnowledge(
                        shop_id=shop.id, title="退换货", content="七天无理由", enabled=True
                    ),
                    CustomerServiceKnowledge(
                        shop_id=shop.id, title="停用话术", content="顺丰加急", enabled=False
                    ),
                ]
            )
            session.commit()
            self.shop_id = shop.id

        self.manager = SimpleNamespace(Session=self.sessions, engine=engine)
        self.service = IndexService()

    def _build(self):
        with mock.patch("service.index_service.db_manager", self.manager):
            service = self.service
            service._components_ready = True
            service._embedding = FakeEmbedding()
            service._store = None
            return service.rebuild_shop(self.shop_id)

    def test_rebuild_only_indexes_enabled_knowledge(self):
        count = self._build()
        self.assertEqual(count, 2)
        with self.sessions() as session:
            rows = session.query(KnowledgeChunk).all()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.embedding is not None for row in rows))

    def test_vector_search_recalls_semantic_match(self):
        self._build()
        with mock.patch("service.index_service.db_manager", self.manager):
            hits = self.service.search(self.shop_id, "发什么快递", top_k=3, min_score=0.5)
        self.assertTrue(hits)
        self.assertIn("顺丰", hits[0]["text"])
        self.assertGreaterEqual(hits[0]["score"], 0.99)

    def test_delete_source_removes_chunks(self):
        self._build()
        with mock.patch("service.index_service.db_manager", self.manager):
            with self.sessions() as session:
                target = session.query(CustomerServiceKnowledge).filter_by(title="物流合作").one()
                target_id = target.id
            self.service.delete_source(self.shop_id, "customer_service", target_id)
        with self.sessions() as session:
            remaining = session.query(KnowledgeChunk).all()
        self.assertEqual(len(remaining), 1)
        self.assertNotEqual(remaining[0].source_id, target_id)


@unittest.skipUnless(
    importlib.util.find_spec("chromadb") is not None, "chromadb 未安装"
)
class ChromaBackendTests(IndexServiceTests):
    """用真实 Chroma 跑一遍建库、检索与删除，验证封装层兼容性。"""

    def _build(self):
        from service.vector_store import ChromaVectorStore

        store = ChromaVectorStore(str(Path(self.tmp.name) / "chroma"))
        self.assertTrue(store.available, "Chroma 初始化失败")
        with mock.patch("service.index_service.db_manager", self.manager):
            self.service._components_ready = True
            self.service._embedding = FakeEmbedding()
            self.service._store = store
            return self.service.rebuild_shop(self.shop_id)


class KnowledgeFusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        engine = create_engine(f"sqlite:///{Path(self.tmp.name) / 'kb.db'}")
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(bind=engine)
        Base.metadata.create_all(engine)

        with self.sessions() as session:
            channel = Channel(channel_name="douyin")
            session.add(channel)
            session.flush()
            shop = Shop(channel_id=channel.id, shop_id="shop-1", shop_name="测试店")
            session.add(shop)
            session.flush()
            cs = CustomerServiceKnowledge(
                shop_id=shop.id, title="物流合作", content="顺丰包邮", enabled=True
            )
            session.add(cs)
            session.commit()
            self.cs_id = cs.id

        self.manager = SimpleNamespace(Session=self.sessions, engine=engine)
        with mock.patch("database.knowledge_service.db_manager", self.manager):
            self.knowledge = KnowledgeService()

    def test_vector_hit_is_returned_even_without_keyword_match(self):
        with mock.patch.object(
            self.knowledge,
            "_vector_search",
            return_value=[
                {
                    "uid": f"customer_service:{self.cs_id}:0",
                    "source_type": "customer_service",
                    "source_id": self.cs_id,
                    "text": "顺丰包邮",
                    "score": 0.92,
                }
            ],
        ):
            result = self.knowledge.search_knowledge(shop_id="shop-1", query="发什么快递")
        self.assertEqual([item.id for item in result["customer_service_knowledge"]], [self.cs_id])
        self.assertIn("document_knowledge", result)

    def test_keyword_leg_still_works_when_vector_is_unavailable(self):
        with mock.patch.object(self.knowledge, "_vector_search", return_value=[]):
            result = self.knowledge.search_knowledge(shop_id="shop-1", query="顺丰")
        self.assertEqual([item.id for item in result["customer_service_knowledge"]], [self.cs_id])


if __name__ == "__main__":
    unittest.main()
