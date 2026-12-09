"""
搜索客服知识工具
====================

根据关键词和店铺ID搜索客服知识。
"""
from typing import Optional, Union
from pydantic import BaseModel, Field
from Agent.CustomerAgent.custom.tool_decorator import agent_tool

from database.knowledge_service import KnowledgeService
from core.di_container import container

# 从DI容器获取服务实例
def _get_knowledge_service() -> KnowledgeService:
    """Resolve lazily so tool imports do not depend on DI bootstrap order."""
    return container.get(KnowledgeService)


class SearchCustomerServiceKnowledgeParams(BaseModel):
    """搜索客服知识参数"""
    query: str = Field(..., description="搜索关键词（必须提供）")
    shop_id: Optional[Union[str, int]] = Field(default=None, description="店铺ID（必须提供）")


@agent_tool(
    name="search_customer_service_knowledge",
    description="搜索客服知识库，查找商品介绍、规格参数、用法、价格，以及售后政策、物流、退换货等知识。商品咨询和售后问题都应先调用此工具；query 传核心关键词（如「海飞丝 洗发水」），不要传整句口语问句。",
    param_model=SearchCustomerServiceKnowledgeParams,
)
def search_customer_service_knowledge(params: SearchCustomerServiceKnowledgeParams) -> str:
    """
    搜索客服知识

    Args:
        params: SearchCustomerServiceKnowledgeParams
            query: 搜索关键词
            shop_id: 店铺ID

    Returns:
        格式化的客服知识
    """
    if not params.shop_id:
        return "[错误：缺少店铺ID，无法搜索客服知识]"

    if not params.query:
        return "[错误：缺少搜索关键词，无法搜索客服知识]"

    knowledge_service = _get_knowledge_service()
    result = knowledge_service.search_knowledge(
        shop_id=params.shop_id,
        query=params.query,
        goods_id=None,
    )

    return knowledge_service.format_search_result(result)
