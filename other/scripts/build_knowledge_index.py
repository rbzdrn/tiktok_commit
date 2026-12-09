"""重建店铺 RAG 索引。

用法：
    python scripts/build_knowledge_index.py --channel douyin --shop-id 123456
    python scripts/build_knowledge_index.py --channel douyin --shop-id 123456 --file doc.pdf

建库前需要在 config.json 的 embedding 段配置模型，或设置环境变量
EMBEDDING_MODEL / EMBEDDING_API_KEY / EMBEDDING_API_BASE。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import config  # noqa: E402
from database.knowledge_service import KnowledgeService  # noqa: E402
from service.index_service import get_index_service  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="重建店铺 RAG 索引")
    parser.add_argument("--channel", required=True, help="渠道名称，例如 douyin / pinduoduo")
    parser.add_argument("--shop-id", required=True, help="平台店铺 ID")
    parser.add_argument(
        "--file",
        action="append",
        default=[],
        help="可选：额外导入的文档路径，可重复传多次",
    )
    parser.add_argument(
        "--doc-only",
        action="store_true",
        help="只导入 --file 文档，不重建商品/客服知识索引",
    )
    args = parser.parse_args()

    service = get_index_service()
    if not service.enabled:
        print("向量检索未启用。请在 config.json 的 embedding 段填写 model_name 与 api_key，")
        print("或设置 EMBEDDING_MODEL / EMBEDDING_API_KEY / EMBEDDING_API_BASE 环境变量。")
        print(f"当前 vector_backend={config.get('embedding.vector_backend', 'auto')}")
        return 1

    knowledge = KnowledgeService()
    db_shop_id = knowledge._resolve_shop_id(args.shop_id, channel_name=args.channel)
    if db_shop_id is None:
        print(f"未找到店铺: channel={args.channel}, shop_id={args.shop_id}")
        return 1

    for filepath in args.file:
        count = service.index_document(db_shop_id, filepath)
        print(f"文档导入: {filepath} -> {count} chunks")

    if not args.doc_only:
        count = service.rebuild_shop(db_shop_id)
        print(f"商品/客服知识重建: {count} chunks")

    service.wait_idle()
    print(f"索引完成: db_shop_id={db_shop_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
