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

# 知识库问答类型 -> 中文标签，拼进模型上下文时用
_QA_CN = {
    "price": "价格", "stock": "库存", "spec": "规格", "material": "材质",
    "usage": "用法", "ship": "物流", "promo": "活动", "service": "售后",
    "buy": "购买",
}


class Generator:
    def __init__(self, llm=None, use_llm: bool = False, seed: int | None = None,
                 commerce: bool = True):
        self.llm = llm
        self.use_llm = use_llm and llm is not None
        self.rng = random.Random(seed)
        self.current = kb.PRODUCTS[0]     # 主播当前在讲的款，默认第一款
        # 非带货直播间关掉商品知识库和带货话术：没有商品上下文时硬答，
        # 只会答非所问（实测「键盘多少钱」回了咖啡价格）。
        self.commerce = bool(commerce)

    def set_commerce(self, v: bool) -> None:
        self.commerce = bool(v)

    # ---------------- 主入口

    def generate(self, text: str, intent: Intent, nickname: str) -> Reply | None:
        if not self.commerce and intent.label in ("product_qa", "order"):
            return None
        if intent.label == "order":
            return self._urge(nickname)
        if intent.label not in ("product_qa", "social"):
            return None

        # 知识库能命中就直接用模板：模型一次 1 秒左右，模板是毫秒级。
        # 直播答疑/欢迎讲究即时，不能为了「说法好听」让观众等一秒。
        if intent.label == "product_qa" and self._kb_hit(text) is not None:
            return self._product_qa(text, nickname)
        if intent.label == "social":
            return self._social(text, nickname)

        # 模型兜底（当前不接 RAG，只带「正在讲的款」当上下文）；
        # 接口不可用时自动退回模板，保证直播不中断。
        if self.use_llm:
            got = self._llm_reply(text, intent, nickname)
            if got:
                return Reply(got, "model", None, 0.6)

        if intent.label == "product_qa":
            return self._product_qa(text, nickname)
        return self._social(text, nickname)

    def generate_model(self, text: str, intent: Intent, nickname: str) -> Reply | None:
        """纯模型回复：不查知识库、不套模板；模型失败就跳过。"""
        if not self.use_llm:
            return None
        try:
            fn = getattr(self.llm, "write_chat_reply", None)
            got = fn(text) if fn else self._llm_reply(text, intent, nickname, with_kb=False)
        except Exception:
            return None
        got = self._clean(got or "")
        if len(got) < 2:
            return None
        return Reply(got, "model", None, 0.6)

    def _kb_hit(self, text: str):
        named = kb.find_product(text)
        if named is not None:
            return kb.lookup(text, product=named)
        if kb.looks_like_question(text):
            return kb.lookup(text, product=self.current)
        return None

    def _urge(self, nickname: str) -> Reply:
        tmpl = self.rng.choice(kb.URGE_TEMPLATES)
        return Reply(self._fill(tmpl, nickname or "宝子", self.current),
                     "template", "order:urge", 0.9)

    def _llm_reply(self, text: str, intent: Intent, nickname: str,
                   with_kb: bool = True) -> str | None:
        # 只有商品咨询才带商品资料；闲聊带上它，模型会硬塞推销。
        # with_kb=False 是纯模型测试模式：不给商品、不给知识库。
        if with_kb:
            prod = self.current.name if intent.label == "product_qa" else ""
            ctx = {"nickname": nickname, "product": prod}
            if intent.label == "product_qa":
                ctx["kb"] = self._kb_context(text)
        else:
            ctx = {"nickname": nickname}
        try:
            got = self.llm.write_reply(text, context=ctx)
        except Exception:
            return None
        got = self._clean(got or "")
        return got if len(got) >= 2 else None

    def _retrieve(self, text: str, top: int = 2) -> list:
        """按别名/名称字面重叠做轻量检索，不引入向量库。

        真实弹幕经常只提一两个关键词（"炸锅"、"枕头"），所以别名命中
        权重最高；名称里的汉字重叠作为补充，分数低只用来补位。
        """
        text_chars = set(re.findall(r"[\u4e00-\u9fff]", text))
        scored: list[tuple[float, object]] = []
        for p in kb.PRODUCTS:
            score = sum(len(a) for a in p.aliases if a and a in text)
            name_chars = set(re.findall(r"[\u4e00-\u9fff]", p.name))
            score += len(name_chars & text_chars) * 0.5
            if score > 0:
                scored.append((score, p))
        scored.sort(key=lambda x: -x[0])
        return [p for _, p in scored[:top]]

    def _kb_context(self, text: str) -> str:
        """当前在讲的款 + 关键词检索 top-2，拼成模型可引用的资料块。"""
        prods = []
        for p in [self.current] + self._retrieve(text, 2):
            if p not in prods:
                prods.append(p)

        lines = ["可引用的商品资料（只根据这些回答，资料里没有的不要编）："]
        for p in prods:
            parts = [f"商品：{p.name}", f"价格：{p.price}",
                     f"库存：{p.stock or '以直播间为准'}"]
            if p.spec:
                parts.append(f"规格：{p.spec}")
            if p.material:
                parts.append(f"材质：{p.material}")
            if p.ship:
                parts.append(f"物流：{p.ship}")
            for qa in p.qa[:4]:
                label = _QA_CN.get(qa.intent_key, "问答")
                parts.append(f"{label}：{qa.answer}")
            lines.append("- " + "；".join(parts))
        return "\n".join(lines)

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

    def welcome(self, nickname: str) -> Reply:
        """进场欢迎：进来一个就发一条，不走随机。"""
        name = nickname or "宝子"
        tmpls = kb.WELCOME_TEMPLATES if self.commerce else kb.WELCOME_GENERIC_TEMPLATES
        tmpl = self.rng.choice(tmpls)
        return Reply(self._fill(tmpl, name, self.current), "template",
                     "enter:welcome", 0.95)

    def goodbye(self, nickname: str) -> Reply:
        """离开话术：跟进场欢迎共用一套限流策略，但状态独立。"""
        name = nickname or "宝子"
        tmpl = self.rng.choice(kb.LEAVE_TEMPLATES)
        return Reply(self._fill(tmpl, name, self.current), "template",
                     "leave:goodbye", 0.9)

    def _social(self, text: str, nickname: str) -> Reply:
        prod = kb.find_product(text) or self.current
        name = nickname or "宝子"

        if re.search(r"谢谢|感谢|多谢|辛苦了|支持|关注", text):
            tmpls = kb.THANKS_TEMPLATES if self.commerce else kb.THANKS_GENERIC_TEMPLATES
            tmpl = self.rng.choice(tmpls)
            return Reply(self._fill(tmpl, name, prod), "template", "social:thanks", 0.9)

        if re.search(r"好看|好听|讲得|专业|学到|厉害", text):
            reply = (f"谢谢{name}，等下还有几个款要过，别走～" if self.commerce
                     else f"谢谢{name}，喜欢就多待一会儿～")
            return Reply(reply, "template", "social:praise", 0.9)

        if re.search(r"^(主播|小姐姐|帅哥)?\s*(你好|您好|哈喽|hello|hi|嗨|在吗|来了|早上好|晚上好)",
                     text, re.I) \
                or re.match(r"^[?？!！。.~～\s哈6d👍❤️🔥😂]*$", text):
            if self.rng.random() < 0.8 or not self.commerce:
                tmpls = kb.WELCOME_TEMPLATES if self.commerce else kb.WELCOME_GENERIC_TEMPLATES
                tmpl = self.rng.choice(tmpls)
                return Reply(self._fill(tmpl, name, prod), "template",
                             "social:welcome", 0.9)
            urge = self.rng.choice(kb.URGE_TEMPLATES)
            return Reply(self._fill(urge, name, prod), "template",
                         "social:urge", 0.85)

        if re.search(r"赞|点赞", text):
            tmpl = self.rng.choice(kb.FAREWELL_TEMPLATES)
            return Reply(self._fill(tmpl, name, prod), "template", "social:like", 0.88)

        tail = "想了解哪个商品直接问我" if self.commerce else "有问题直接打在公屏"
        return Reply(f"{name}好，{tail}。", "template", "social:generic", 0.7)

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
