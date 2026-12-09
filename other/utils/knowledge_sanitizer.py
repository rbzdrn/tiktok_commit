"""知识文本对客脱敏。

知识库素材里混着两类不该出现在买家面前的东西：

1. **平台内部术语**——「划线价」。运营侧这么叫，对客话术叫「原价」。
2. **内部经营字段**——成本价、供应商、库存预警值。这些是给运营看的，
   一旦被念给买家，等于把进货价和供货渠道直接摊开。

2026-12-02 抖音会话里 AI 对买家说「¥49.90（原价¥69.90）」，源头就是
`日用品商品价格库存表.csv` 的「成本价(元)」「划线价(元)」列和
`日用品商品知识手册.md` 的「（划线价 ¥59.90）」写法被整条喂进了上下文。
拼多多窗口同时说出「（划线价 ¥69.90）」——两个渠道同一份素材、同一个
模型，所以修复放在检索结果交给模型之前那一步，天然覆盖全渠道。

清洗只做两件事：

- **术语换写**：划线价 → 原价。数值本身可以讲（商家允许拿原价做对比），
  不能讲的是这个内部叫法。
- **字段整剔**：内部字段连同它的值、以及被它切开的一个分隔符一起删掉，
  避免留下「；；」或行尾孤零零的逗号。

刻意不「一删到底」：售价、库存、月销量、卖点都是买家该知道的，
过度清洗会让模型答不出价格，那比泄漏更糟。

已知边界：只认「键 + 值」的键值对写法（CSV 分号行、Markdown 短横线项、
括号补充说明）。若某天素材改用带「成本价」列的 Markdown 表格，
表格单元格形式不会被这里拦截，需要在入库侧拆列处理。
"""
from __future__ import annotations

import re
from typing import Any

__all__ = [
    "sanitize_knowledge_text",
    "contains_internal_field",
    "strip_internal_leak",
    "has_internal_leak",
]


# 术语换写。顺序有意义：先把长词换掉，否则「划线价格」会变成「原价格」。
_TERM_REWRITES = (
    ("划线价格", "原价"),
    ("划线价", "原价"),
)

# 内部字段键名。按长度降序拼进正则，保证「成本价格」优先于「成本价」、
# 「成本价」优先于「成本」匹配，不会留下「格: 22.50」这样的残尾。
_INTERNAL_KEYS = (
    "库存预警值",
    "安全库存值",
    "成本价格",
    "进货价格",
    "采购价格",
    "供货价格",
    "预警库存",
    "安全库存",
    "库存阈值",
    "成本价",
    "进货价",
    "采购价",
    "供货价",
    "拿货价",
    "批发价",
    "毛利率",
    "利润率",
    "供应商",
    "供货商",
    "采购渠道",
    "成本",
    "进价",
    "底价",
    "毛利",
    "利润",
)

_KEYS_RE = "|".join(
    re.escape(key) for key in sorted(_INTERNAL_KEYS, key=len, reverse=True)
)

# 一个内部字段 = 键名 + 可选的单位括号 + 值。
#
# 值有两种写法，都要认：
#   「成本价(元): 22.50」「供应商：恒安纸业」   → 冒号键值对
#   「（成本价 ¥30.20）」                      → 只有数值、没有冒号
#
# 无冒号分支要求紧跟数字，否则「降低成本」「供应商体系」这类正文会被误删。
_VALUE_PATTERN = r"(?:[：:]\s*[^；;，,、|｜\n]*|¥?\s*\d[\d.,]*)"
_INTERNAL_FIELD_RE = re.compile(
    rf"(?:{_KEYS_RE})\s*(?:[（(]\s*元?\s*[）)])?\s*{_VALUE_PATTERN}"
)

# 字段被挖掉后留下的空壳。
#
# 分隔符集合刻意不含「|」：Markdown 表格用竖线分段，把它当分隔符清扫会把
# 「| RY-1003 | 海飞丝 | ¥49.90 |」削成「RY-1003 | 海飞丝 | ¥49.90」，
# 表格首尾的框线被吃掉、整行结构塌掉。键值行用的是「；」和「，」，
# 不含竖线，因此排除竖线不影响正常清洗。
_EMPTY_PARENS_RE = re.compile(r"[（(]\s*[）)]")
_SEP_BEFORE_SEP_RE = re.compile(r"[；;，,、][ \t]*(?=[；;，,、])")
_LEADING_SEP_RE = re.compile(r"^[ \t]*[；;，,、][ \t]*", re.MULTILINE)
_TRAILING_SEP_RE = re.compile(r"[；;，,、][ \t]*(?=\n|$)", re.MULTILINE)

# 清洗收敛上限。分隔符可能连续三个以上（；；；），单次替换只能削掉一个，
# 但正常情况下两三轮就稳定；设个上限防止正则来回打转。
_MAX_PASSES = 8


def sanitize_knowledge_text(value: Any) -> str:
    """把知识文本清洗成可以对客讲的样子。

    输入任意类型（ORM 字段可能是 None / int），输出字符串；
    空输入返回空串，调用方无需额外判空。
    """
    text = "" if value is None else str(value)
    if not text:
        return ""

    for source, target in _TERM_REWRITES:
        text = text.replace(source, target)

    for _ in range(_MAX_PASSES):
        cleaned = _INTERNAL_FIELD_RE.sub("", text)
        cleaned = _EMPTY_PARENS_RE.sub("", cleaned)
        cleaned = _SEP_BEFORE_SEP_RE.sub("", cleaned)
        cleaned = _LEADING_SEP_RE.sub("", cleaned)
        cleaned = _TRAILING_SEP_RE.sub("", cleaned)
        if cleaned == text:
            break
        text = cleaned

    return text


def contains_internal_field(value: Any) -> bool:
    """原文是否含内部字段键名（不做值匹配）。

    给测试和后续审计用：想知道某段知识「有没有资格对客」，不必真清洗一遍。
    """
    text = "" if value is None else str(value)
    return bool(re.search(_KEYS_RE, text))


# ---------------------------------------------------------------------------
# 出站拦截：模型自己写出来的口语化泄漏
#
# 上面那套是「入库/检索侧」清洗，认的是键值对写法。模型读完知识后会用
# 自己的话复述，写法完全不同：
#
#   「这款成本价是30.2元」
#   「我们是从宝洁（中国）供应商那边拿货的」
#   「毛利大概19.7元」
#
# 这些句子结构上没有任何键值对特征，清洗正则会整句放行。而它们比结构化
# 泄漏更糟：模型是主动表述，读起来像商家在亲口交代进货价。
#
# 这里换成「按句拦截」：一句话里只要出现内部词，整句删掉。判定粒度是
# 句子而不是词，因为删词会留下「亲，这款是元，原价69.9元」这种残句，
# 比删整句更难让买家看懂。
#
# 只删句子、不重写句子：改写需要理解语义，脚本做不到；漏掉的句子由
# 提示词约束兜底，两层都失效才会真泄漏。
# ---------------------------------------------------------------------------

# 句内出现即整句拦截的内部词。与 _INTERNAL_KEYS 有意不同：
# 「成本」「利润」这类泛词在正常营销话术里也常见（「降低成本」「性价比高」），
# 出站按词拦截会误删买家可见的正常回复，所以这里只收窄到明确指向内部经营的词。
_LEAK_PHRASES = (
    "成本价", "成本价格", "进货价", "进价", "采购价", "采购价格",
    "供货价", "拿货价", "批发价", "底价",
    "毛利率", "利润率", "毛利", "利润",
    "供应商", "供货商", "采购渠道",
    "库存预警值", "安全库存", "库存阈值",
)

_LEAK_RE = "|".join(
    re.escape(phrase) for phrase in sorted(_LEAK_PHRASES, key=len, reverse=True)
)

# 一句话的边界：中文句读 + 换行。保留分隔符本身，按出现位置切回来。
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;~\n])")

_EMPTY_LINE_RE = re.compile(r"\n{3,}")


def strip_internal_leak(text: Any) -> str:
    """删掉回复里提到内部经营信息的句子。

    返回清洗后的文本；若整条回复都是内部信息（没有剩余内容），返回空串，
    由调用方决定兜底话术——**不能**在这里编话术，回复内容属于业务决策。
    """
    content = "" if text is None else str(text)
    if not content:
        return ""

    kept = [
        sentence for sentence in _SENTENCE_SPLIT_RE.split(content)
        if not re.search(_LEAK_RE, sentence)
    ]
    cleaned = "".join(kept)
    cleaned = _EMPTY_LINE_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def has_internal_leak(text: Any) -> bool:
    """回复里是否提到内部经营信息。给日志告警和测试用。"""
    return bool(re.search(_LEAK_RE, "" if text is None else str(text)))
