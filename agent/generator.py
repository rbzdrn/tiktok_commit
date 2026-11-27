# -*- coding: utf-8 -*-
"""话术生成。模板填槽为主，模型只做兜底改写。

为什么不让模型主导：同一个问题它每次给 5 种说法，观众看着像精神分裂。
模板一致、可控、可审计，模型只在「模板填不出来」时上场。

当前商品（current）的机制：
真实弹幕里没人说全名（"还有货吗"、"多少钱"），所以记住「主播这会儿在讲哪个款」。
谁提到哪个商品，current 就切过去；没提到就用 current。
"""

from __future__ import annotations

import random
import re

from . import kb
from .models import Intent, Reply

# 反套路：同样的开场不要连着用
_openers = ["", "", "", "宝子，", "姐妹，", "同学，", "这位朋友，"]


class Generator:
    def __init__(self, llm=None, use_llm: bool = False, seed: int | None = None):
        self.llm = llm
        self.use_llm = use_llm and llm is not None
        self.rng = random.Random(seed)
        self.current = kb.PRODUCTS[0]     # 主播当前在讲的款，默认第一款

    # ---------------- 主入口

    def generate(self, text: str, intent: Intent, nickname: str) -> Reply | None:
        if intent.label == "product_qa":
            return self._product_qa(text, nickname)
        if intent.label == "social":
            return self._social(text, nickname)
        if intent.label == "order":
            return Reply("（促单节点：请主播口播）", "none", confidence=0.0)
        return None

    def note_mention(self, text: str) -> None:
        """谁提到哪个商品，current 切过去。主链路每来一条弹幕都可以调。"""
        p = kb.find_product(text)
        if p is not None:
            self.current = p

    # ---------------- 商品咨询

    def _product_qa(self, text: str, nickname: str) -> Reply | None:
        named = kb.find_product(text)
        if named is not None:
            self.current = named

        # 1) 明确提到商品 -> 用那个商品查
        if named is not None:
            hit = kb.lookup(text, product=named)
            if hit is None:
                # 知道是哪个商品但不知道问什么：引导问具体点，别乱答
                return Reply(
                    f"{named.name}这块你具体想问什么？价格、规格、发货、售后我都能答，"
                    f"也可以直接看左下角购物车 {named.pid[-1]} 号。",
                    "fallback", f"{named.pid}:guide", 0.5,
                )
            return self._answer(hit, nickname)

        # 2) 没提商品，但是在问商品问题 -> 用 current
        if kb.looks_like_question(text):
            hit = kb.lookup(text, product=self.current)
            if hit is not None:
                return self._answer(hit, nickname, ctx_used=True)

        # 3) 都没命中：绝不瞎编
        if self.use_llm:
            try:
                got = self.llm.write_reply(text, context={"nickname": nickname})
                if got:
                    return Reply(got, "model", None, 0.6)
            except Exception:
                pass

        names = "、".join(p.name for p in kb.PRODUCTS)
        return Reply(
            self.rng.choice(kb.CLARIFY_TEMPLATES).replace("{names}", names),
            "fallback", None, 0.4,
        )

    def _answer(self, hit: kb.KBHit, nickname: str, ctx_used: bool = False) -> Reply:
        body = hit.answer
        if nickname and self.rng.random() < 0.35:
            body = self.rng.choice(_openers) + body
        src = "template"
        conf = 0.95
        if ctx_used:
            # 用了「当前款」的上下文，置信度降一档——万一他问的是别的款呢
            conf = 0.85
        return Reply(self._clean(body), src, hit.key, conf)

    # ---------------- 互动话术

    def _social(self, text: str, nickname: str) -> Reply:
        prod = kb.find_product(text) or self.current
        name = nickname or "宝子"

        if re.search(r"谢谢|感谢|多谢|辛苦了|支持|关注", text):
            tmpl = self.rng.choice(kb.THANKS_TEMPLATES)
            return Reply(self._fill(tmpl, name, prod), "template", "social:thanks", 0.9)

        if re.search(r"好看|好听|讲得|专业|学到|厉害", text):
            return Reply(f"谢谢{name}，等下还有几个款要过，别走～", "template",
                         "social:praise", 0.9)

        if re.search(r"^(主播|小姐姐|帅哥)?\s*(你好|您好|哈喽|hello|hi|嗨|在吗|来了|早上好|晚上好)",
                     text, re.I) \
                or re.match(r"^[?？!！。.~～\s哈6d👍❤️🔥😂]*$", text):
            if self.rng.random() < 0.55:
                tmpl = self.rng.choice(kb.WELCOME_TEMPLATES)
                return Reply(self._fill(tmpl, name, prod), "template",
                             "social:welcome", 0.9)
            urge = self.rng.choice(kb.URGE_TEMPLATES)
            return Reply(self._fill(urge, name, prod), "template",
                         "social:urge", 0.85)

        if re.search(r"赞|点赞", text):
            tmpl = self.rng.choice(kb.FAREWELL_TEMPLATES)
            return Reply(self._fill(tmpl, name, prod), "template", "social:like", 0.88)

        return Reply(f"{name}好，想了解哪个商品直接问我。", "template",
                     "social:generic", 0.7)

    # ---------------- 工具

    def _fill(self, tmpl: str, name: str, prod) -> str:
        return self._clean(tmpl
                           .replace("{name}", name)
                           .replace("{product}", prod.name)
                           .replace("{price}", prod.price)
                           .replace("{stock}", prod.stock))

    @staticmethod
    def _clean(s: str) -> str:
        s = re.sub(r"\s+", " ", s).strip()
        if len(s) > 80:
            s = s[:78] + "…"
        return s
