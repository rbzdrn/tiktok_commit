# -*- coding: utf-8 -*-
"""商品知识库 + 高频问题应答。

设计原则（来自需求分析 V1）：**命不中就不说，不能乱说。**
所以这里没有「模糊生成」，只有「精确命中 -> 填槽」和「不知道就反问」。

关于商品上下文：真实直播里观众很少说全名（"还有货吗"、"这个多少钱"），
所以有一个 `current` 概念——主播当前正在讲的款。谁提到哪个商品，current 就切过去。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class QAPair:
    intent_key: str      # price / stock / spec / material / ship / promo / service / buy / usage
    patterns: list[str]  # 正则，命中即算这个问题
    answer: str          # 模板，槽位已经填好（这里不做运行期填槽，避免拼错）


@dataclass
class Product:
    pid: str
    name: str
    aliases: list[str]
    price: str
    origin_price: str
    stock: str
    spec: str
    material: str
    usage: str
    ship: str
    promo: str
    service: str
    qa: list[QAPair] = field(default_factory=list)


def _std_qa(p: "Product") -> list[QAPair]:
    """标准问题集。所有商品共用同一批问法，答案里带各自的商品信息。"""
    return [
        QAPair("price",
               [r"多少钱|什么价|价格|几块|几米|多少米|咋卖|怎么卖|优惠|便宜|打折|几折|什么价位"],
               f"{p.name}现在到手价 {p.price}，原价 {p.origin_price}，{p.promo}"),
        QAPair("stock",
               [r"还有货|有货|库存|现货|抢完|没货|还能买|补货|还有吗|有吗|还剩|卖完"],
               f"{p.name}现在只剩 {p.stock}，拍下就能发，手慢真的会空。"),
        QAPair("spec",
               [r"什么规格|多大|尺寸|容量|几件|几个|规格|型号|尺码|多高|多重|几盒|几瓶|几袋|多少克|多少毫升"],
               f"{p.name}规格是{p.spec}，{p.material}。"),
        QAPair("material",
               [r"什么材质|材料|成分|含什么|安全吗|能用多久|质量|成分表|有没有添加|添加剂|干净吗"],
               f"{p.name}是{p.material}，{p.service}"),
        QAPair("usage",
               [r"怎么用|怎么吃|怎么喝|怎么弄|直接吃|直接喝|能用在哪|适合什么|能烤|能做|要注意"],
               f"{p.name}用法：{p.usage}"),
        QAPair("ship",
               [r"几天到|什么时候发|发货|包邮|快递|多久能到|运费|顺丰|当天发"],
               f"{p.ship}，拍下就走。"),
        QAPair("promo",
               [r"有券吗|优惠券|活动|福袋|赠品|满减|划算|有礼物吗|送什么|送啥|买.*送"],
               f"{p.promo}，现在拍最划算。"),
        QAPair("service",
               [r"能退吗|退货|换货|售后|保修|七天|无理由|坏了怎么办|包退"],
               f"{p.service}"),
        QAPair("buy",
               [r"怎么买|哪里买|购物车|小黄车|链接|下单|拍哪个|怎么拍|在哪拍|在哪买|几号链接"],
               f"点左下角购物车，第 {p.pid[-1]} 个就是{p.name}，{p.price}。"),
    ]


PRODUCTS: list[Product] = [
    Product(
        pid="P001",
        name="天水花牛苹果",
        aliases=["花牛苹果", "花牛", "天水花牛", "天水苹果", "这苹果", "粉苹果"],
        price="39.9 元 5 斤装",
        origin_price="59.9 元",
        stock="200 箱",
        spec="5 斤净果装，单果 75-85mm，约 10-12 个，纸箱加网套",
        material="甘肃天水秦州区高山果园直发，花牛品种，自然成熟，不打蜡、不催熟",
        usage="洗净直接吃，喜欢粉面口感放 2-3 天更绵；也能做果泥、蒸苹果",
        ship="下单后 48 小时内发，中通或邮政包邮，偏远地区需补运费",
        promo="两箱减 5 元，坏果包赔",
        service="支持 7 天无理由退换；坏果、烂果 24 小时内拍照联系客服，按个包赔",
    ),
    Product(
        pid="P002",
        name="天水红富士苹果",
        aliases=["红富士", "红富士苹果", "富士苹果", "天水红富士", "冰糖心苹果", "脆苹果"],
        price="39.9 元 5 斤装",
        origin_price="59.9 元",
        stock="150 箱",
        spec="5 斤净果装，单果 80-90mm，约 8-10 个，纸箱加网套",
        material="甘肃天水麦积区高山果园直发，红富士品种，昼夜温差大，部分有冰糖心，不打蜡",
        usage="洗净直接吃，冷藏后更脆；也能榨汁、做沙拉",
        ship="下单后 48 小时内发，中通或邮政包邮，偏远地区需补运费",
        promo="两箱减 5 元，坏果包赔",
        service="支持 7 天无理由退换；坏果、烂果 24 小时内拍照联系客服，按个包赔",
    ),
]


# 商品别名 -> Product
_ALIAS: dict[str, Product] = {}


def _rebuild_alias() -> None:
    _ALIAS.clear()
    for p in PRODUCTS:
        _ALIAS[p.pid.lower()] = p
        for a in p.aliases:
            if a:
                _ALIAS[a] = p


def _find_existing(name: str, aliases: list[str]) -> Product | None:
    for p in PRODUCTS:
        if p.name == name:
            return p
        if any(a in p.aliases for a in aliases):
            return p
    return None


def _load_external_products() -> None:
    """合并 agent/data/kb.json。缺文件 / 格式不对都不报错，直播不能因此起不来。

    外置条目字段：{name, price, stock, aliases[], qa:[{q,a}]}。
    同名（或别名重叠）的商品与内置条目合并，只补充价格/库存/别名/问答。
    """
    path = Path(__file__).resolve().parent / "data" / "kb.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return

    items = raw.get("products") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return

    next_id = 900
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        aliases = [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()]
        if name not in aliases:
            aliases.append(name)
        price = str(item.get("price") or "").strip()
        stock = str(item.get("stock") or "").strip()

        qa: list[QAPair] = []
        for i, pair in enumerate(item.get("qa") or []):
            if not isinstance(pair, dict):
                continue
            q = str(pair.get("q") or "").strip()
            a = str(pair.get("a") or "").strip()
            if q and a:
                qa.append(QAPair(f"qa{i + 1}", [re.escape(q)], a))

        existing = _find_existing(name, aliases)
        if existing is not None:
            if price:
                existing.price = price
            if stock:
                existing.stock = stock
            for a in aliases:
                if a not in existing.aliases:
                    existing.aliases.append(a)
            # 外置问答放最前面：同一句话内置标准问法和自定义问法都能命中时，
            # 以 kb.json 里维护的更具体答案为准。
            existing.qa[0:0] = qa
            continue

        next_id += 1
        PRODUCTS.append(Product(
            pid=f"X{next_id}",
            name=name,
            aliases=aliases,
            price=price or "以直播间为准",
            origin_price=price,
            stock=stock or "以直播间为准",
            spec="", material="", usage="", ship="", promo="", service="",
            qa=qa,
        ))


for _p in PRODUCTS:
    _p.qa = _std_qa(_p)
_load_external_products()
_rebuild_alias()


def find_product(text: str) -> Product | None:
    """从文本里找商品。长别名优先，避免「咖啡」抢了「咖啡液」。"""
    best, best_len = None, 0
    for alias, prod in _ALIAS.items():
        if alias in text and len(alias) > best_len:
            best, best_len = prod, len(alias)
    return best


def get_product(pid: str) -> Product | None:
    for p in PRODUCTS:
        if p.pid == pid:
            return p
    return None


# 问题模式（不管问的是哪个商品都算「在问商品」）——用于「没指定商品时反问」
QUESTION_PATTERNS = [
    r"多少钱|什么价|价格|几块|咋卖|怎么卖|优惠|便宜|打折",
    r"还有货|有货|库存|现货|抢完|没货|还能买|补货|还有吗|还剩|卖完",
    r"什么规格|多大|尺寸|容量|几件|几个|规格|型号|尺码|多高|多重|几盒|几瓶|几斤|净重|带箱",
    r"什么材质|材料|成分|含什么|安全吗|质量|添加剂",
    r"怎么用|怎么吃|怎么喝|怎么弄|直接吃|直接喝|适合什么|能烤|能做",
    r"几天到|什么时候发|发货|包邮|快递|多久能到|运费|顺丰",
    r"有券吗|优惠券|活动|赠品|满减|划算|送什么|送啥",
    r"能退吗|退货|换货|售后|保修|七天|无理由",
    r"怎么买|哪里买|购物车|小黄车|链接|下单|拍哪个|怎么拍",
    # 苹果类常见问法：不补这几条会掉到「你问的是哪一个」
    r"怎么保存|保存|放多久|冷藏|坏果|烂果|磕碰|打蜡|催熟|农药|农残",
    r"甜吗|甜不甜|酸吗|酸不酸|粉吗|粉不粉|脆吗|脆不脆|削皮|氧化|果锈|冰糖心|怎么办",
]


def looks_like_question(text: str) -> bool:
    return any(re.search(p, text) for p in QUESTION_PATTERNS)


@dataclass
class KBHit:
    product_id: str
    intent_key: str
    answer: str
    matched_pattern: str

    @property
    def key(self) -> str:
        return f"{self.product_id}:{self.intent_key}"


def lookup(text: str, product: Product | None = None) -> KBHit | None:
    """精确规则命中。显式传入的 product（当前在讲的款）优先级最高。"""
    prod = product or find_product(text)
    if prod is None:
        return None
    for qa in prod.qa:
        for pat in qa.patterns:
            if re.search(pat, text):
                return KBHit(prod.pid, qa.intent_key, qa.answer, pat)
    return None


# ---------------------------------------------------------------- 通用话术

WELCOME_TEMPLATES = [
    "欢迎{name}进直播间，想了解哪个商品直接问我就行～",
    "欢迎{name}，{product}今天有活动，可以看看左下角购物车。",
    "欢迎{name}！有问题随时打在公屏，我盯着呢。",
]

# 非带货直播间用：不提商品，避免在别人房间硬推
WELCOME_GENERIC_TEMPLATES = [
    "欢迎{name}进直播间，随便看看，有问题打在公屏～",
    "欢迎{name}！新来的宝子先点个关注不迷路～",
    "欢迎{name}，今天陪大家多聊会儿～",
    "欢迎{name}，待会儿还有内容，别急着走～",
]

LEAVE_TEMPLATES = [
    "感谢{name}的陪伴，下次再来～",
    "慢走{name}，随时回来看看～",
    "{name}再见，记得常来～",
]

FAREWELL_TEMPLATES = [
    "谢谢{name}的支持，有问题随时说～",
    "收到{name}的赞，喜欢你多待会儿。",
]

THANKS_TEMPLATES = [
    "谢谢{name}！{product}今天这个价是真划算。",
    "感谢{name}关注，有想看的商品跟我说。",
]

# 非带货直播间的致谢话术：不绑定商品
THANKS_GENERIC_TEMPLATES = [
    "谢谢{name}的支持，喜欢就多待一会儿～",
    "感谢{name}，有问题随时打在公屏。",
]

# 互动话术里能塞进去的促单句（每次随机挑一句，避免复读机）
URGE_TEMPLATES = [
    "{product}现在{price}，只剩 {stock} 了。",
    "想要的赶紧下手，{product}只剩 {stock} 了。",
    "{product}这个价今天最后一场，只剩 {stock} 了。",
]

# 含糊提问（没说商品）时的反问
CLARIFY_TEMPLATES = [
    "你问的是哪一个呀？今天有{names}，打名字我就答。",
    "说下具体是哪个款，{names}我都能答，不然容易答错。",
]

# 敏感 / 违规 / 竞品词
# kind: block = 直接不发；rewrite = 改成合规说法后发
SENSITIVE = [
    (r"全网最低|最便宜|最低价|绝对|第一|唯一|史上最|国家级|顶级", "绝对化用语", "rewrite"),
    (r"微信|加v|vx|薇信|私聊|加我|电话|手机号|扣扣|qq群|扫码", "导流站外", "block"),
    (r"假货|骗子|垃圾|退钱|投诉|12315|举报|曝光|维权", "客诉风险", "block"),
    (r"死|傻|滚|蠢|脑子有病|恶心|恶臭|你妈|妈的|fuck|sb", "辱骂攻击", "block"),
    (r"政治|政府|领导|六四|台独|港独", "涉政", "block"),
    (r"治好|治疗|疗效|包治|降血糖|抗癌|药效|医院", "医疗宣称", "block"),
    (r"包赚|稳赚|理财|投资|股票|基金|荐股|返利|刷单", "金融荐股", "block"),
]

# 竞品词：不拦，但绝不能在回复里出现
COMPETITOR_WORDS = ["拼多多", "淘宝", "京东", "快手", "小红书", "天猫", "苏宁", "抖音商城"]

# 违规话术替换表（闸 C 的 rewrite 用）
SANITIZE_MAP = [
    (r"全网最低", "这个价真的很合适"),
    (r"最便宜", "很划算"),
    (r"最低价", "很合适的价格"),
    (r"史上最", "很少见"),
    (r"绝对", "确实"),
    (r"第一", "很靠前"),
    (r"唯一", "少有的"),
    (r"国家级|顶级", "很不错的"),
]


def sanitize(text: str) -> tuple[str, list[str]]:
    """把违规说法改掉，返回 (改后文本, 改掉的词)。"""
    out, hit = text, []
    for pat, rep in SANITIZE_MAP:
        if re.search(pat, out):
            hit.append(pat)
            out = re.sub(pat, rep, out)
    return out, hit


def scan_sensitive(text: str) -> tuple[str | None, str, str]:
    """返回 (处理方式, 类别, 命中的词)。处理方式 = block / rewrite / None。"""
    for pat, cat, action in SENSITIVE:
        m = re.search(pat, text)
        if m:
            return action, cat, m.group(0)
    return None, "", ""


def has_competitor(text: str) -> str | None:
    for w in COMPETITOR_WORDS:
        if w in text:
            return w
    return None
