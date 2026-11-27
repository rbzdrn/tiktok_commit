# -*- coding: utf-8 -*-
"""意图分类。三档降级：规则 -> 字符 n-gram 相似度 -> LLM。

规则优先不是为了准，是为了**能解释**。看板上每条被跳过的弹幕都得说得出理由
（"命中 hostile 规则：'傻'"，而不是"模型觉得是恶意"）。
"""

from __future__ import annotations

import re
from collections import Counter

from .models import Intent

# ---------------------------------------------------------------- 规则层

# (意图, 正则, 证据模板)
RULES: list[tuple[str, str, str]] = [
    # ---------- 恶意：优先级最高，一票否决
    ("hostile", r"傻|蠢|滚|去死|死全家|垃圾主播|骗子|退钱|假货|恶心|恶臭|你妈|妈的|智障|sb|傻逼|nmsl|fuck|滚出",
     "辱骂/攻击词：{m}"),
    ("hostile", r"举报|投诉|12315|曝光|维权|找你们老板",
     "客诉/维权表达：{m}"),
    ("hostile", r"台独|港独|六四|政治|政府|领导|习近平|敏感词",
     "涉政内容：{m}"),
    ("hostile", r"刷单|返利|加微信|加v|vx|薇信|私聊|扫码|qq群",
     "导流/违规推广：{m}"),

    # ---------- 商品咨询
    ("product_qa", r"多少钱|什么价|价格|几块|几米|多少米|咋卖|怎么卖|优惠|便宜|打折|几折|什么价位",
     "价格类问询：{m}"),
    ("product_qa", r"还有货|有货|库存|现货|抢完|没货|还能买|补货|还有吗|还剩|卖完|有吗",
     "库存类问询：{m}"),
    ("product_qa", r"什么规格|多大|尺寸|容量|几件|几个|规格|型号|尺码|多高|多重|几盒|几瓶|几袋|多少克|多少毫升",
     "规格类问询：{m}"),
    ("product_qa", r"什么材质|材料|成分|含什么|安全吗|能用多久|质量|成分表|有没有添加|添加剂|干净吗",
     "材质类问询：{m}"),
    ("product_qa", r"怎么用|怎么吃|怎么喝|怎么弄|直接吃|直接喝|适合什么|能烤|能做|要注意",
     "用法类问询：{m}"),
    ("product_qa", r"几天到|什么时候发|发货|包邮|快递|多久能到|运费|顺丰|当天发",
     "物流类问询：{m}"),
    ("product_qa", r"能退吗|退货|换货|售后|保修|七天|无理由|坏了怎么办|包退",
     "售后类问询：{m}"),
    ("product_qa", r"怎么买|哪里买|购物车|小黄车|链接|下单|拍哪个|怎么拍|在哪拍|在哪买|几号链接",
     "购买路径问询：{m}"),
    ("product_qa", r"有券吗|优惠券|活动|福袋|赠品|满减|划算|有礼物吗|送什么|送啥",
     "活动类问询：{m}"),

    # ---------- 下单驱动（只读不发，但要看板上高亮提醒主播）
    ("order", r"上链接|上架|改价|下架|库存告急|最后\s*\d+\s*(单|件|组|台)|倒计时|秒杀|快抢",
     "促单节点信号：{m}"),

    # ---------- 互动话术
    ("social", r"^(主播|小姐姐|帅哥)?\s*(你好|您好|哈喽|hello|hi|嗨|在吗|来了|早上好|晚上好)",
     "打招呼：{m}"),
    ("social", r"谢谢|感谢|多谢|辛苦了|支持一下|关注了|关注了主播",
     "致谢/关注：{m}"),
    ("social", r"^[?？!！。.~～\s]*$|^哈+$|^哈+哈*$|^6+$|^d+$|^[👍❤️🔥😂]{1,5}$",
     "无信息互动：{m}"),
    ("social", r"主播好看|声音好听|讲得不错|讲得好|专业|学到了",
     "正向反馈：{m}"),
]

_INTENT_PRIORITY = {"hostile": 0, "order": 1, "product_qa": 2, "social": 3}

# ---------------------------------------------------------------- 相似度层
# 每类给几句原型，用字符 bigram Jaccard 兜住规则没覆盖的说法。
PROTOTYPES: dict[str, list[str]] = {
    "product_qa": [
        "这个多少钱啊", "发货快不快", "有什么优惠吗", "这个质量怎么样",
        "尺寸是多大的", "能不能退货", "怎么下单", "还有库存吗",
    ],
    "social": [
        "主播你好", "谢谢主播", "关注了", "讲得真好", "哈哈哈",
    ],
    "order": [
        "什么时候上链接", "改价了没有", "库存还剩多少",
    ],
    "chitchat": [
        "主播哪里人", "今天吃什么", "你也玩这个游戏吗", "这个背景音乐叫什么",
    ],
    "hostile": [
        "这主播真垃圾", "骗子退钱", "我要举报你",
    ],
}


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"[\s\W_]+", "", s.lower())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _jaccard(a: str, b: str) -> float:
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    inter = len(ba & bb)
    return inter / (len(ba) + len(bb) - inter)


class Classifier:
    """无状态分类器。线程安全。"""

    # 相似度阈值，低于它就别猜了
    SIM_THRESHOLD = 0.34

    def __init__(self, llm=None, enable_llm: bool = True):
        self.llm = llm
        self.enable_llm = enable_llm and llm is not None
        self._stats = Counter()

    # ---------------- 对外

    def classify(self, text: str) -> Intent:
        text = (text or "").strip()
        if not text:
            return Intent("unknown", 0.0, "空消息")

        hit = self._rule(text)
        if hit is not None:
            self._stats[f"rule:{hit.label}"] += 1
            return hit

        sim = self._similarity(text)
        if sim is not None:
            self._stats[f"sim:{sim.label}"] += 1
            return sim

        if self.enable_llm:
            try:
                got = self.llm.classify_intent(text)   # 约定返回 dict(label, confidence, evidence)
                if got:
                    self._stats[f"llm:{got['label']}"] += 1
                    return Intent(got["label"], float(got.get("confidence", 0.5)),
                                  f"模型判定：{got.get('evidence', '')}"[:120])
            except Exception as e:      # 模型挂了不能拖垮主链路
                self._stats["llm:error"] += 1
                return Intent("unknown", 0.0, f"模型不可用且无规则命中（{type(e).__name__}）")

        self._stats["unknown"] += 1
        return Intent("unknown", 0.0, "规则与相似度均未命中")

    @property
    def stats(self) -> dict:
        return dict(self._stats)

    # ---------------- 内部

    def _rule(self, text: str) -> Intent | None:
        hits: list[tuple[int, Intent]] = []
        for label, pat, ev in RULES:
            m = re.search(pat, text)
            if m:
                prio = _INTENT_PRIORITY.get(label, 9)
                # 规则命中给 0.95；多条同类命中加权到 0.98 封顶
                conf = 0.95
                hits.append((prio, Intent(label, conf, ev.format(m=m.group(0)))))
        if not hits:
            return None
        # 优先级高的赢；同优先级取更早出现的（RULES 里越靠前越具体）
        hits.sort(key=lambda x: x[0])
        best = hits[0][1]
        same = [h for h in hits if h[0] == hits[0][0]]
        if len(same) > 1:
            best.confidence = min(0.99, 0.95 + 0.01 * len(same))
            best.evidence = " / ".join(h[1].evidence for h in same[:3])
        return best

    def _similarity(self, text: str) -> Intent | None:
        best_label, best_score, best_proto = None, 0.0, ""
        for label, protos in PROTOTYPES.items():
            for p in protos:
                s = _jaccard(text, p)
                if s > best_score:
                    best_label, best_score, best_proto = label, s, p
        if best_label is None or best_score < self.SIM_THRESHOLD:
            return None
        # 相似度置信度按比例缩放，最高 0.85（永远低于规则命中，避免误判盖住规则）
        conf = min(0.85, 0.5 + best_score * 0.5)
        return Intent(best_label, conf, f"相似「{best_proto}」({best_score:.2f})")
