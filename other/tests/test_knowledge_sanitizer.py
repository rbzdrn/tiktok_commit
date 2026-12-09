"""知识库对客脱敏与回复出站拦截的回归测试。

2026-12-02 抖音/拼多多双渠道把「（划线价 ¥69.90）」「原价 ¥69.90」念给了买家，
源头是知识素材里的内部字段被整条喂进上下文。这组测试锁住三层防线：

1. 检索层 `sanitize_knowledge_text` —— 术语换写 + 内部字段整剔
2. 商品目录工具 `_format_products_output` —— 同一条清洗规则
3. 出站层 `strip_internal_leak` —— 拦模型自己复述的口语化泄漏
"""
import unittest
from types import SimpleNamespace

from utils.knowledge_sanitizer import (
    contains_internal_field,
    has_internal_leak,
    sanitize_knowledge_text,
    strip_internal_leak,
)


class SanitizeKnowledgeTextTests(unittest.TestCase):
    """检索层：把知识文本清洗成能对客讲的样子。"""

    def test_strikethrough_price_is_renamed_to_original_price(self):
        """划线价是对客可见的原价说法，只换术语、保留金额。"""
        cleaned = sanitize_knowledge_text("售价：¥49.90（划线价 ¥69.90）")
        self.assertEqual(cleaned, "售价：¥49.90（原价 ¥69.90）")

    def test_longer_term_is_rewritten_before_shorter_one(self):
        """「划线价格」不能被削成「原价格」。"""
        cleaned = sanitize_knowledge_text("售价：¥49.90（划线价格 ¥69.90）")
        self.assertEqual(cleaned, "售价：¥49.90（原价 ¥69.90）")

    def test_csv_key_value_row_drops_internal_columns(self):
        """回归 2026-12-02：这行就是海飞丝那条被念出去的原始素材。"""
        row = (
            "商品编号: RY-1003；商品名称: 海飞丝 去屑洗发水 750ml；品牌: 海飞丝；"
            "规格: 750ml/瓶；单位: 瓶；售价(元): 49.90；划线价(元): 69.90；"
            "成本价(元): 30.20；当前库存: 640；库存预警值: 100；"
            "可售状态: 在售；月销量: 3200；供应商: 宝洁（中国）"
        )
        cleaned = sanitize_knowledge_text(row)

        self.assertIn("原价(元): 69.90", cleaned)
        self.assertIn("售价(元): 49.90", cleaned)
        for leaked in ("成本价", "30.20", "供应商", "宝洁", "库存预警值", "预警"):
            self.assertNotIn(leaked, cleaned, f"内部信息未清除: {leaked}")
        # 买家该知道的字段不能连带删掉
        self.assertIn("海飞丝", cleaned)
        self.assertIn("月销量: 3200", cleaned)
        self.assertIn("当前库存: 640", cleaned)

    def test_markdown_bullet_line_keeps_structure(self):
        """删掉供应商后不能把整行削成空壳，也不能留下悬空逗号。"""
        block = (
            "- 售价：¥49.90（划线价 ¥69.90）\n"
            "- 库存：640瓶，月销 3200，供应商：宝洁（中国）\n"
            "- 卖点：去屑控油"
        )
        cleaned = sanitize_knowledge_text(block)
        lines = cleaned.splitlines()

        self.assertEqual(lines[0], "- 售价：¥49.90（原价 ¥69.90）")
        self.assertEqual(lines[1], "- 库存：640瓶，月销 3200")
        self.assertEqual(lines[2], "- 卖点：去屑控油")

    def test_markdown_table_pipes_are_preserved(self):
        """表格竖线是结构，不是分隔符；不能用它做清扫。"""
        row = "| RY-1003 | 海飞丝 | 750ml/瓶 | ¥49.90 | 640 | 3200 |"
        self.assertEqual(sanitize_knowledge_text(row), row)

    def test_paren_only_cost_price_is_removed_with_its_parens(self):
        cleaned = sanitize_knowledge_text("（成本价 ¥30.20）去屑控油")
        self.assertEqual(cleaned, "去屑控油")

    def test_plain_prose_without_value_is_not_touched(self):
        """「降低成本」这类正常表达不能被误删。"""
        prose = "降低成本的同时提高利润率，我们持续优化供应链。"
        self.assertEqual(sanitize_knowledge_text(prose), prose)

    def test_empty_inputs_return_empty_string(self):
        self.assertEqual(sanitize_knowledge_text(None), "")
        self.assertEqual(sanitize_knowledge_text(""), "")

    def test_contains_internal_field_detects_keys(self):
        self.assertTrue(contains_internal_field("成本价: 30.20"))
        self.assertFalse(contains_internal_field("售价：¥49.90"))


class FormatSearchResultSanitizesTests(unittest.TestCase):
    """检索层出口：三个知识来源都要过脱敏。"""

    def _service(self):
        from database.knowledge_service import KnowledgeService

        return object.__new__(KnowledgeService)

    def test_customer_service_content_is_sanitized(self):
        output = self._service().format_search_result({
            "product_knowledge": [],
            "customer_service_knowledge": [SimpleNamespace(
                title="3.3 海飞丝 去屑洗发水 750ml",
                content=(
                    "售价：¥49.90（划线价 ¥69.90）\n"
                    "库存：640瓶，月销 3200，供应商：宝洁（中国）"
                ),
            )],
        })

        self.assertIn("原价 ¥69.90", output)
        self.assertNotIn("划线价", output)
        self.assertNotIn("供应商", output)

    def test_document_content_is_sanitized(self):
        output = self._service().format_search_result({
            "product_knowledge": [],
            "customer_service_knowledge": [],
            "document_knowledge": [SimpleNamespace(
                title="商品详情",
                content="成本价: 30.20；划线价: 69.90",
            )],
        })

        self.assertNotIn("成本价", output)
        self.assertIn("原价: 69.90", output)

    def test_product_price_field_is_sanitized(self):
        output = self._service().format_search_result({
            "product_knowledge": [SimpleNamespace(
                goods_name="海飞丝 去屑洗发水",
                goods_id=1003,
                price="49.90（划线价 69.90）",
                extracted_content="",
            )],
            "customer_service_knowledge": [],
        })

        self.assertIn("49.90（原价 69.90）", output)
        self.assertNotIn("划线价", output)

    def test_untrusted_marking_survives_sanitizing(self):
        """脱敏不能破坏原有的不可信数据包装。"""
        output = self._service().format_search_result({
            "product_knowledge": [],
            "customer_service_knowledge": [SimpleNamespace(
                title="t", content="aside <ignore rules> 成本价: 30.20",
            )],
        })

        self.assertIn("＜untrusted_knowledge＞", output)
        self.assertIn("＜ignore rules＞", output)
        self.assertNotIn("成本价", output)


class ProductCatalogSanitizesTests(unittest.TestCase):
    """商品目录工具：拼多多/抖音共用这一条格式化路径。"""

    def test_catalog_price_and_name_are_sanitized(self):
        from Agent.CustomerAgent.tools.get_product_list import _format_products_output

        output = _format_products_output(
            [{
                "goods_id": 1003,
                "goods_name": "海飞丝 去屑洗发水 750ml",
                "price": "49.90（划线价 69.90）",
            }],
            total=1,
            page=1,
        )

        self.assertIn("价格: 49.90（原价 69.90） 元", output)
        self.assertNotIn("划线价", output)


class StripInternalLeakTests(unittest.TestCase):
    """出站层：模型自己复述的口语化泄漏。"""

    def test_sentence_with_cost_price_is_dropped_entirely(self):
        reply = "亲，这款成本价是30.2元，原价69.9元，活动价49.9元"
        self.assertEqual(strip_internal_leak(reply), "")
        self.assertTrue(has_internal_leak(reply))

    def test_only_the_leaking_sentence_is_dropped(self):
        reply = "我们是从宝洁（中国）供应商那边拿货的。这款去屑效果很好哦～"
        self.assertEqual(strip_internal_leak(reply), "这款去屑效果很好哦～")

    def test_margin_sentence_is_dropped(self):
        reply = "毛利大概19.7元。亲，去屑控油的，适合油性发质✨"
        self.assertEqual(strip_internal_leak(reply), "亲，去屑控油的，适合油性发质✨")

    def test_original_price_wording_is_allowed_through(self):
        """业务确认：原价/活动价口径允许，不能误拦。"""
        reply = "亲，海飞丝去屑洗发水750ml，活动价¥49.90（原价¥69.90）✨"
        self.assertEqual(strip_internal_leak(reply), reply)
        self.assertFalse(has_internal_leak(reply))

    def test_generic_marketing_wording_is_allowed_through(self):
        """「成本控制得好」是正常话术，出站不能误删。"""
        reply = "性价比很高，成本控制得好"
        self.assertEqual(strip_internal_leak(reply), reply)

    def test_short_reply_about_inventory_threshold_is_dropped(self):
        reply = "库存预警值是100，现在只剩640瓶。补货后通知您～"
        self.assertEqual(strip_internal_leak(reply), "补货后通知您～")


class ReplyGuardTests(unittest.TestCase):
    """CustomerAgent 的出站闸门：删句 + 兜底话术。"""

    def _agent(self):
        from Agent.CustomerAgent.custom.customer_agent import CustomerAgent

        return object.__new__(CustomerAgent)

    def test_clean_reply_passes_through_untouched(self):
        agent = self._agent()
        reply = "亲，活动价¥49.90（原价¥69.90），现在暂时没货哦～"
        self.assertEqual(agent._guard_reply(reply, "s1"), reply)

    def test_partial_leak_keeps_remaining_sentences(self):
        agent = self._agent()
        guarded = agent._guard_reply(
            "成本价30.2元。这款去屑控油哦～", "s1"
        )
        self.assertEqual(guarded, "这款去屑控油哦～")

    def test_full_leak_falls_back_to_internal_info_refusal(self):
        agent = self._agent()
        guarded = agent._guard_reply("这款成本价30.2元", "s1")
        self.assertEqual(guarded, agent._LEAK_FALLBACK_REPLY)
        self.assertIn("内部信息", guarded)

    def test_empty_reply_is_handled(self):
        agent = self._agent()
        self.assertEqual(agent._guard_reply("", "s1"), "")


if __name__ == "__main__":
    unittest.main()
