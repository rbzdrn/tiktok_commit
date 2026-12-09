# -*- coding: utf-8 -*-
"""把弹幕监听、Agent 流水线、看板拼起来。

两种模式：
  --demo      假弹幕跑一遍（不用浏览器，答辩演示/调参用）
  默认        真连直播间
"""

from __future__ import annotations

import argparse
import random
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from queue import Empty, Queue

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.config import Config, DATA_DIR          # noqa: E402
from agent.audit import AuditLog                    # noqa: E402
from agent.console import ConsoleServer           # noqa: E402
from agent.core import AgentCore                  # noqa: E402
from agent.llm import LLMClient                   # noqa: E402
from agent.metrics import Metrics                 # noqa: E402
from agent.stats import LiveStats, SimulatedBusiness, StatsHub  # noqa: E402
from danmaku_base import detect_platform             # noqa: E402


# ---------------------------------------------------------------- 假弹幕

DEMO_LINES = [
    "这个咖啡多少钱", "咖啡液怎么卖", "还有货吗", "几盒装啊", "什么时候发货",
    "能退吗", "主播你好", "谢谢主播讲这么细", "关注了", "哈哈哈",
    "666", "主播好看", "空气炸锅多少钱", "炸锅多大的", "这个材质安全吗",
    "乳胶枕什么规格", "枕头还有吗", "奶昔怎么买", "哪天下单划算",
    "上链接", "库存告急别刷了", "给个优惠券呗", "包邮吗",
    "这主播真垃圾", "骗子退钱", "我要举报", "加微信聊聊",
    "主播哪里人", "背景音乐叫什么", "你也玩这个游戏吗",
    "今天天气不错", "晚饭吃啥", "隔壁卖得比你便宜",
    "冷萃咖啡能直接喝吗", "炸锅能烤蛋糕吗", "枕头会不会塌",
    "买两盒送什么", "怎么拍", "小黄车在哪", "秒杀还有几单",
]
DEMO_USERS = ["小满", "阿离", "晚风", "橘子汽水", "老谢", "叶小龙", "白露",
              "陈杰炜", "一只猫", "糖不甜", "路过的", "慢慢来"]


class FakeMsg:
    """长得像 Danmaku，够 AgentCore 用。"""

    def __init__(self, nickname: str, content: str, kind="chat"):
        self.nickname = nickname
        self.content = content
        self.kind = kind
        self.msg_kind = kind
        self.ts = time.strftime("%H:%M:%S")
        self.epoch_ms = int(time.time() * 1000)
        self.room_id = "DEMO"
        self.msg_id = f"demo-{self.epoch_ms}-{random.randint(0,9999)}"
        self.raw = content
        self.latency_ms = 0


def demo_feed(core: AgentCore, mode: str = "mixed", interval: float = 1.2, stop: threading.Event | None = None):
    """往 core 里灌假弹幕。"""
    rng = random.Random(20241127)
    while not (stop and stop.is_set()):
        kind = "chat"
        if mode == "mixed" and rng.random() < 0.25:
            kind = rng.choice(["enter", "like"])
        if kind == "enter":
            core.handle_message(FakeMsg(rng.choice(DEMO_USERS), "来了", "enter"))
        elif kind == "like":
            core.handle_message(FakeMsg(rng.choice(DEMO_USERS), "点亮了", "like"))
        else:
            core.handle_message(FakeMsg(rng.choice(DEMO_USERS), rng.choice(DEMO_LINES), "chat"))
        time.sleep(max(0.05, interval + rng.uniform(-0.35, 0.55)))


# ---------------------------------------------------------------- 情感总结

# 本地兜底用的关键词表：先从样本里数这些词，不够 3 个再用 n-gram 补。
_FALLBACK_KEYWORDS = list(dict.fromkeys([
    "价格", "质量", "物流", "发货", "包装", "味道", "口感", "服务", "客服",
    "售后", "性价比", "赠品", "态度", "快递", "库存", "优惠", "便宜", "划算",
    "好用", "难用", "好吃", "难吃", "太贵", "垃圾", "骗子", "退货", "退款",
    "翻车", "失望", "正品", "假货", "效果", "颜值", "好看", "不错", "喜欢",
    "满意", "谢谢", "支持", "点赞", "推荐", "专业", "讲得", "靠谱", "问题",
    "毛病", "举报", "投诉", "假", "贵",
]))

# n-gram 兜底时不能出现在关键词里的虚词/语气词
_NGRAM_BAD = set("的了是在我你他她它们这那有和就都也还又再会能要真太很挺")


def _ngram_candidates(text: str) -> list[str]:
    out = []
    for seg in re.findall(r"[\u4e00-\u9fff]+", text or ""):
        for n in (2, 3, 4):
            for i in range(len(seg) - n + 1):
                tok = seg[i:i + n]
                if any(ch in _NGRAM_BAD for ch in tok):
                    continue
                out.append(tok)
    return out


def _top_phrases(texts: list[str], n: int = 3) -> list[str]:
    """样本中出现频次最高的关键词/短语。纯本地，不依赖模型。"""
    cnt: Counter = Counter()
    for t in texts:
        for kw in _FALLBACK_KEYWORDS:
            if kw in t:
                cnt[kw] += 1
    picked: list[str] = []
    for kw, _ in cnt.most_common():
        if any(kw in p or p in kw for p in picked):
            continue
        picked.append(kw)
        if len(picked) >= n:
            return picked

    # 关键词不够就用 2~4 字 n-gram 补，优先两字词，避免拼出半截短语
    grams: Counter = Counter()
    for t in texts:
        grams.update(set(_ngram_candidates(t)))
    for tok, _ in sorted(grams.items(), key=lambda x: (-x[1], len(x[0]) != 2, -len(x[0]))):
        if any(tok in p or p in tok for p in picked):
            continue
        picked.append(tok)
        if len(picked) >= n:
            break
    return picked


def _clip(s: str, limit: int = 40) -> str:
    s = (s or "").strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _fallback_summary(texts: list[str], label: str, total: int | None = None) -> list[str]:
    n = len(texts) if total is None else int(total)
    if n <= 0:
        return []
    phrases = _top_phrases(texts, 3)
    if not phrases:
        return [f"共 {n} 条{label}"]
    return [_clip(f"共 {n} 条{label}，集中在：{'、'.join(phrases)}")]


def _llm_summary(llm, texts: list[str], label: str) -> list[str]:
    """只把样本文本喂给模型，要求 2~3 条短句；任何失败都返回空走本地兜底。"""
    if llm is None or not getattr(llm, "ready", False) or not texts:
        return []
    sample = "\n".join(str(t)[:80] for t in texts[:40])
    prompt = (
        f"以下是直播间观众的{label}评论，每行一条：\n{sample}\n\n"
        f"请只根据这些评论归纳 2-3 条短句，每条不超过 40 字，每行一条。"
        "不要编号、不要解释、不要编造评论里没有的信息。"
    )
    try:
        raw = llm._chat([
            {"role": "system", "content": "你只做归纳，不编造，只输出中文短句。"},
            {"role": "user", "content": prompt},
        ], max_tokens=140, temperature=0.2)
    except Exception:
        return []
    if not raw:
        return []

    out: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        s = re.sub(r"^\s*(?:[-*•·]|\d+[.、)）]|[一二三四五六七八九十]+[.、)）])\s*", "", s)
        s = s.strip("“”\"'` ")
        if not s or s in out:
            continue
        out.append(_clip(s))
        if len(out) >= 3:
            break
    return out


class SentimentHolder:
    """总结结果 holder。后台线程写，HTTP 线程读，必须加锁。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {
            "counts": {"positive": 0, "negative": 0, "neutral": 0},
            "positive_summary": [],
            "negative_summary": [],
            "updated": "",
        }

    def update(self, counts: dict, positive: list[str], negative: list[str]) -> None:
        with self._lock:
            self._data = {
                "counts": dict(counts),
                "positive_summary": list(positive),
                "negative_summary": list(negative),
                "updated": time.strftime("%H:%M:%S"),
            }

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "counts": dict(self._data["counts"]),
                "positive_summary": list(self._data["positive_summary"]),
                "negative_summary": list(self._data["negative_summary"]),
                "updated": self._data["updated"],
            }


def _refresh_sentiment(core: AgentCore, llm, holder: SentimentHolder) -> None:
    counts = core.metrics.sentiment_stats()
    samples = core.metrics.sentiment_samples()
    pos_texts = [s.get("text", "") for s in samples["positive"]]
    neg_texts = [s.get("text", "") for s in samples["negative"]]
    pos = _llm_summary(llm, pos_texts, "好评") or _fallback_summary(
        pos_texts, "好评", counts.get("positive", 0))
    neg = _llm_summary(llm, neg_texts, "差评") or _fallback_summary(
        neg_texts, "差评", counts.get("negative", 0))
    holder.update(counts, pos, neg)


def start_sentiment_thread(core: AgentCore, llm, holder: SentimentHolder,
                           stop: threading.Event | None = None,
                           first_delay: float = 30.0, interval: float = 90.0) -> threading.Thread:
    """启动后 30 秒先跑一次，之后每 90 秒刷新一次。"""
    stop = stop or threading.Event()

    def loop():
        if stop.wait(first_delay):
            return
        while not stop.is_set():
            try:
                _refresh_sentiment(core, llm, holder)
            except Exception as e:
                print(f"[sentiment] 总结失败：{type(e).__name__}: {e}",
                      file=sys.stderr, flush=True)
            if stop.wait(interval):
                return

    t = threading.Thread(target=loop, daemon=True, name="sentiment-summary")
    t.start()
    return t


# ---------------------------------------------------------------- 组装

def build(cfg: Config, page_provider=None, llm=None, seed=None,
          audit=None, max_sends: int = 0) -> tuple[AgentCore, StatsHub]:
    core = AgentCore(cfg, llm=llm, seed=seed, audit=audit, max_sends=max_sends)
    core.page_provider = page_provider
    live = LiveStats(page_provider=page_provider, platform=cfg.platform)
    biz = SimulatedBusiness(seed=seed)
    hub = StatsHub(live, biz)
    return core, hub


def make_state_fn(core: AgentCore, hub: StatsHub, cfg: Config, listener_getter=None,
                  sentiment_getter=None):
    def get_state() -> dict:
        listener = listener_getter() if listener_getter else None
        if listener is not None:
            try:
                hub.live.feed_numbers(getattr(listener, "watching", ""),
                                      getattr(listener, "likes", ""))
            except Exception:
                pass
        snap = core.snapshot()
        stats = hub.poll()
        snap["stats"] = stats
        snap["recent"] = core.metrics.latest(40)
        snap["trend"] = core.metrics.timeseries()
        snap["events"] = list(core.metrics.events)
        snap["silence_sec"] = round(core.metrics.silence_sec(), 1)
        snap["top_questions"] = core.metrics.top_questions(8)
        snap["activity"] = core.metrics.activity()
        snap["feed"] = core.metrics.feed_latest(40)
        try:
            snap["sentiment"] = (sentiment_getter() if sentiment_getter
                                 else {"counts": core.metrics.sentiment_stats(),
                                       "positive_summary": [], "negative_summary": [],
                                       "updated": ""})
        except Exception:
            snap["sentiment"] = {"counts": core.metrics.sentiment_stats(),
                                 "positive_summary": [], "negative_summary": [],
                                 "updated": ""}
        # 告警
        alerts = []
        sil = snap["silence_sec"]
        if sil > cfg.alert_silence_sec:
            alerts.append({"level": "warn", "t": time.strftime("%H:%M:%S"),
                           "title": "无弹幕", "detail": f"{sil:.0f}s 没有聊天弹幕"})
        if stats.get("live", {}).get("online") is None:
            alerts.append({"level": "info", "t": time.strftime("%H:%M:%S"),
                           "title": "在线人数未取到", "detail": "页面选择器未命中，显示为 —"})
        snap["alerts"] = alerts
        return snap
    return get_state


def make_control_fn(core: AgentCore):
    def on_control(body: dict) -> dict:
        if "paused" in body:
            core.set_paused(bool(body["paused"]))
        # 测试用：没有观众时，从看板注入一条假弹幕走完整链路
        inj = body.get("inject")
        if isinstance(inj, dict) and inj.get("content"):
            msg = FakeMsg(nickname=inj.get("nickname") or "测试观众",
                          content=str(inj["content"]),
                          kind=inj.get("kind") or "chat")
            d = core.handle_message(msg)
            return {"ok": True, "paused": core.paused,
                    "sent": d.sent, "result": d.send_result,
                    "reply": d.reply.text if d.reply else "",
                    "lat_ms": d.lat_classify_ms + d.lat_generate_ms + d.lat_send_ms}
        return {"ok": True, "paused": core.paused}
    return on_control


# ---------------------------------------------------------------- 入口

_MODE_CN = {
    "shadow": "只读，生成但不发送",
    "dry_run": "演练，只上屏不发送",
    "live": "真实发送",
}

_PLATFORM_CN = {"kuaishou": "快手", "douyin": "抖音"}


def _banner(url: str, cfg, audit=None, demo: bool = False) -> None:
    """启动横幅。做成一块显眼的东西而不是夹在一堆日志里的一行，
    是因为实际用的时候终端前面会滚几十行浏览器/审计日志，找那一行
    「http://127.0.0.1:8902」要往上翻屏。flush=True 是必须的：
    bat 里重定向或 Windows 控制台缓冲时，不 flush 会等到进程退出才显示。
    """
    mode = cfg.send.mode
    lines = [
        ("看板地址", url),
        ("直播间", cfg.room_id or "（未配置）"),
        ("平台", _PLATFORM_CN.get(cfg.platform, cfg.platform)),
        ("发送模式", f"{mode}（{_MODE_CN.get(mode, mode)}）"),
        ("商品上下文", "启用" if cfg.commerce.is_enabled(cfg.room_id)
         else "关闭（非白名单直播间）"),
    ]
    room_url = "" if demo else _room_url(cfg.room_id, cfg.platform)
    if room_url:
        lines.append(("直播间网页", room_url))
    if audit is not None and getattr(audit, "enabled", False):
        lines.append(("审计文件", str(audit.path)))
    width = max(_disp_width(k) + _disp_width(v) for k, v in lines) + 6
    bar = "=" * width
    print("\n" + bar, flush=True)
    print("  直播中控台已启动", flush=True)
    print(bar, flush=True)
    for k, v in lines:
        print(f"  {k}：{v}", flush=True)
    print(bar, flush=True)
    print("  换直播间：直接在这里输入新的地址/房间号并回车，不用重启", flush=True)
    print("  输入 q 或按 Ctrl+C 停止", flush=True)
    print(bar + "\n", flush=True)


def _room_url(room: str, platform: str) -> str:
    """把房间标识补成可点开的完整地址。裸号按平台拼：
    抖音 /<web_rid>，快手 /u/<用户id>。"""
    room = (room or "").strip()
    if not room:
        return ""
    if "://" in room:
        return room
    rid = room.lstrip("@")
    if platform == "douyin":
        return f"https://live.douyin.com/{rid}"
    return f"https://live.kuaishou.com/u/{rid}"


def _disp_width(s: str) -> int:
    """按终端显示宽度算（中文占两格），否则框线对不齐。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s))


def _port_free(host: str, port: int) -> bool:
    """端口能不能绑。故意不设 SO_REUSEADDR——要的就是"别人占着就绑不上"。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _pick_port(host: str, want: int, tries: int = 20) -> int:
    """从 want 往后找第一个空端口。

    为什么不直接用 ConsoleServer 的硬报错：实际用的时候老是「上一个中控台
    没关干净」就把这次启动顶死，而用户根本不关心端口号是 8935 还是 8936。
    只有显式给了 --port 才必须用那个号（那是用户明确要求的），否则自动顺延，
    顺延结果会打在横幅里，用户照那个地址开就行。
    """
    for i in range(tries):
        p = want + i
        if _port_free(host, p):
            if i:
                print(f"[console] 端口 {want} 被占用（多半是上一个中控台没关），"
                      f"改用 {p}", flush=True)
            return p
    print(f"[console] {want}~{want + tries - 1} 都被占用，请先关掉旧进程："
          f"netstat -ano | findstr :{want}", file=sys.stderr, flush=True)
    raise SystemExit(2)


def _ask(prompt: str) -> str:
    """读一行。Ctrl+C 直接退出；stdin 没东西可读（重定向/后台/CI）返回空串，
    让调用方退回配置值，不要卡在那儿等一个永远不会来的回车。"""
    try:
        return input(prompt).strip()
    except KeyboardInterrupt:
        print("\n[room] 已取消")
        raise SystemExit(0)
    except (EOFError, ValueError):
        print()
        return ""


def _ask_platform(default: str) -> str:
    """裸房间号认不出平台，问一句。猜错会静默跑成 0 条，代价太大。"""
    name = _PLATFORM_CN.get(default, default)
    print(f"[room] 裸房间号认不出平台，回车按{name}处理")
    s = _ask("[room] 输入 1=快手 2=抖音（回车=默认）> ")
    return {"1": "kuaishou", "2": "douyin",
            "k": "kuaishou", "快手": "kuaishou",
            "d": "douyin", "抖音": "douyin"}.get(s.lower(), default)


def _ask_room(cfg) -> str:
    """启动前问房间号。返回空串表示沿用配置里的房间。

    只打一行提示，不预先打印当前房间和用法——那两行会把真正的输入框挤下去，
    启动时第一眼看到的应该是「[room] 直播间> 」。用法放在 --help 里。
    """
    cur = cfg.room_id or "（未配置）"
    s = _ask("[room] 直播间> ")
    if not s:
        print(f"[room] 沿用配置：{cur}")
        return ""
    if "://" in s or "." in s:
        return s                      # 是地址，平台交给 detect_platform 认
    # 裸号：拼成对应平台的地址。抖音直播间是 /<web_rid>，快手是 /u/<用户id>
    p = _ask_platform(cfg.platform)
    if p == "douyin":
        return f"https://live.douyin.com/{s.lstrip('@')}"
    return f"https://live.kuaishou.com/u/{s.lstrip('@')}"


def main(argv=None):
    ap = argparse.ArgumentParser(description="直播中控 Agent 中控台")
    ap.add_argument("room", nargs="?", default=None, help="直播间（快手填 /u/ 链接或主播id）")
    # 房间一直是位置参数，但每次都要解释一遍「为什么 --room 不认」，干脆给个别名。
    ap.add_argument("--room", dest="room_opt", default=None,
                    help="同上，等价于位置参数（写成 --room 也能用）")
    ap.add_argument("--platform", choices=["kuaishou", "douyin"], default=None,
                    help="平台，默认用配置里的")
    ap.add_argument("--port", type=int, default=None, help="看板端口，默认 8902")
    ap.add_argument("--demo", action="store_true", help="假弹幕演示模式（不连浏览器）")
    ap.add_argument("--demo-speed", type=float, default=1.2, help="假弹幕间隔秒")
    ap.add_argument("--duration", type=float, default=0, help="跑多久后自动退出，0=一直跑")
    ap.add_argument("--headless", action="store_true", help="无头浏览器")
    ap.add_argument("--user-data", default=None, help="浏览器用户目录（WS 版默认 .edge-live）")
    ap.add_argument("--source", choices=["ws", "dom"], default="ws",
                    help="快手弹幕来源：ws=WebSocket 旁路（默认，毫秒级，需登录态），dom=页面轮询")
    ap.add_argument("--live-send", action="store_true", help="真的发送（默认演练）")
    ap.add_argument("--test-send", default=None, metavar="文本",
                    help="启动后先发一条测试弹幕，用来确认发送链路")
    ap.add_argument("--max-sends", type=int, default=0,
                    help="测试用：实际发送成功达到该条数后不再发送（0=不限制）")
    ap.add_argument("--llm-only", action="store_true",
                    help="纯模型回复：跳过知识库/模板，只对像提问的弹幕调模型（测试用）")
    ap.add_argument("--allow-self-events", action="store_true",
                    help="测试用：允许机器人自己的进场/离开触发欢迎/送别；"
                         "正式直播不要开，避免自己欢迎自己")
    ap.add_argument("--send-interval", type=float, default=None, metavar="秒",
                    help="全局发送间隔：两条之间至少等这么久（测试用，仅本次生效）")
    ap.add_argument("--shadow", action="store_true",
                    help="只读模式：生成话术但不发送（审核期/别人直播间用）")
    ap.add_argument("--ask-room", action="store_true",
                    help="启动前先提示输入房间号（不传房间号参数时默认就会问）")
    ap.add_argument("--no-ask", action="store_true",
                    help="不提示，直接用命令行参数或配置里的房间（后台/定时启动用）")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--no-open-room", action="store_true",
                    help="只开看板，不额外打开直播间网页（采集器那个浏览器窗口里"
                         "已经是直播间画面了，默认会再开一个方便你把手机/副屏摆着看）")
    ap.add_argument("--audit", default=None,
                    help="审计 CSV 路径，默认 agent/data/audit_<时间>.csv")
    ap.add_argument("--no-audit", action="store_true", help="不写审计文件")
    args = ap.parse_args(argv)
    if args.room_opt:
        args.room = args.room_opt

    cfg = Config.load()
    persist = False

    # 先问房间：演示模式不连浏览器，问了也白问，所以跳过。
    if not args.demo and not args.no_ask and not args.room:
        room = _ask_room(cfg)
        if room:
            cfg.room_id = room
            persist = True

    if args.platform:
        cfg.platform = args.platform
        persist = True
    if args.room:
        cfg.room_id = args.room
        persist = True
    # 没显式给 --platform 时按房间地址判断平台：换 room 就等于换平台。
    # 裸房间号/空地址认不出，沿用配置里的 platform。
    if not args.platform:
        guess = detect_platform(cfg.room_id)
        if guess and guess != cfg.platform:
            cfg.platform = guess
            persist = True
            print(f"[live] 按房间地址识别平台：{guess}")
    if args.port:
        cfg.http_port = args.port
        persist = True
    if args.live_send:
        cfg.send.mode = "live"
        persist = True
    if args.shadow:
        cfg.send.mode = "shadow"
        persist = True
    if args.demo:
        # 演示模式放宽风控，否则假弹幕一进来就被频率闸挡光，看板全是 0。
        # 这些覆盖只在内存里生效，不写回配置文件——免得演练一次把线上参数带歪。
        cfg.risk.global_capacity = 20
        cfg.risk.global_refill_sec = 0.8
        cfg.risk.user_capacity = 3
        cfg.risk.user_refill_sec = 6.0
        cfg.risk.cooldown_sec = 8.0
    if persist:
        cfg.save()

    # 发送间隔覆盖只在本进程生效，不写回配置，免得测试参数污染日常运行
    if args.send_interval and args.send_interval > 0:
        gap = float(args.send_interval)
        cfg.risk.global_capacity = 1
        cfg.risk.global_refill_sec = gap
        cfg.risk.user_capacity = 1
        cfg.risk.user_refill_sec = max(60.0, gap)
        cfg.risk.cooldown_sec = max(60.0, gap)
    # 房间定了才知道开哪个采集器；空地址在这里拦下，否则浏览器起来后才发现
    if not args.demo and not (cfg.room_id or "").strip():
        print("[room] 没给直播间地址。用 --demo 跑演示，或重新启动并输入地址。",
              file=sys.stderr)
        raise SystemExit(2)

    stop = threading.Event()
    listener = None
    page_provider = None

    # 审计：默认开，一场一个文件。写盘失败不该拦着直播，所以是 best-effort。
    if args.no_audit:
        audit = AuditLog(enabled=False)
    else:
        try:
            audit = AuditLog(path=args.audit)
            print(f"[audit] 审计文件：{audit.path}")
        except Exception as e:
            print(f"[audit] 打不开审计文件（{e}），本次只跑不落盘")
            audit = None

    llm = None
    if cfg.llm.enabled:
        llm = LLMClient(cfg.llm)
        if llm.ready:
            print(f"[llm] 已启用：{cfg.llm.model} @ {cfg.llm.base_url}")
        else:
            print(f"[llm] 配置不全（base_url / model / 环境变量 {cfg.llm.api_key_env}），退回模板")
            llm = None

    # 先把核心与统计建好（还不连浏览器），这样看板能先起来。
    # 顺序很重要：以前是先连浏览器再起看板，浏览器一旦卡住或崩掉，
    # 看板就永远轮不到启动，用户那边只看到终端里一堆日志、打不开页面。
    core, hub = build(cfg, page_provider=None, llm=llm, seed=7 if args.demo else None,
                      audit=audit, max_sends=args.max_sends)

    if args.llm_only:
        core.llm_only = True
        if not (llm and getattr(llm, "ready", False)):
            print("[warn] --llm-only 需要可用的模型；当前模型未就绪，不会发送",
                  flush=True)

    if args.allow_self_events:
        core.allow_self_events = True
        print("[test] 允许机器人自己的进场/离开触发欢迎/送别", flush=True)

    # 评论情感总结：后台线程，启动 30s 后跑第一次，之后每 90s 刷新。
    sent_holder = SentimentHolder()
    start_sentiment_thread(core, llm, sent_holder, stop)

    # 采集器在下面才创建，看板拿它的方式只能是个延迟取值的壳子。
    holder: dict = {"listener": None}

    server = ConsoleServer(make_state_fn(core, hub, cfg, lambda: holder["listener"],
                                         sent_holder.snapshot),
                           make_control_fn(core),
                           port=_pick_port("127.0.0.1", cfg.http_port, tries=1 if args.port else 20)
                           ).start()
    url = server.url
    _banner(url, cfg, audit, demo=args.demo)

    if not args.no_open:
        # 打开两个页面：看板和直播间。用户站在镜头前，切屏本身是负担，
        # 所以启动就把两个都摆出来，看板放前一个 tab（先 open 的在前）。
        try:
            import webbrowser
            webbrowser.open(url)
            if not args.no_open_room and not args.demo and (cfg.room_id or "").strip():
                webbrowser.open(_room_url(cfg.room_id, cfg.platform))
        except Exception:
            pass

    if args.demo:
        print("[demo] 假弹幕演示模式，不连接浏览器")
        t = threading.Thread(target=demo_feed,
                             args=(core, "mixed", args.demo_speed, stop),
                             daemon=True, name="demo-feed")
        t.start()
    else:
        # 延迟导入，demo 模式下不需要 DrissionPage
        source = args.source
        if cfg.platform == "douyin":
            from douyin.douyin_danmaku import DanmakuListener

            if source == "ws":
                print("[live] 抖音暂无 WS 旁路版，改用 DOM 版")
                source = "dom"
        elif source == "ws":
            from kuaishou.kuaishou_ws import KuaishouWSListener as DanmakuListener
        else:
            from kuaishou.kuaishou_danmaku import KuaishouListener as DanmakuListener

        user_data = args.user_data
        if source == "ws":
            # 匿名浏览器会被快手判定「请求过快」，连 WebSocket 都不建；
            # .edge-live 是登录过一次的专用配置目录（见 README/对话记录）
            user_data = user_data or str(ROOT / ".edge-live")
            if args.headless:
                print("[live] WS 旁路在无头模式下容易拿不到流，建议去掉 --headless")
        else:
            # DOM 版也必须给一个专用配置目录：不给的话 Edge 会复用用户
            # 正在用的主 profile，复用的 profile 不会开调试端口 → 等 15 秒
            # 后报「浏览器调试端口 9222 15 秒内未就绪」。这条踩过两次。
            user_data = user_data or str(ROOT / f".edge-{cfg.platform}")

        listener = DanmakuListener(room=cfg.room_id, headless=args.headless,
                                   user_data=user_data, verbose=True)
        holder["listener"] = listener
        if source == "ws":
            print(f"[live] 弹幕来源：WS 旁路，浏览器配置 {user_data}")
            # 在线/点赞从 WS 帧里取，后台统计线程不要再碰页面
            hub.live.page_provider = None
        else:
            hub.live.page_provider = lambda: getattr(listener, "page", None)

        # 发送线程必须能拿到页面对象；之前只给了统计线程，导致 live 模式下
        # 每条回复都以「没有可用的页面对象」失败（测试发送却能过）。
        core.page_provider = lambda: getattr(listener, "page", None)

        # 收与处解耦：WS 线程只入队，决策在 worker 里做。
        # 否则模型一次调用 1–2 秒，弹幕一密就积压，延迟能涨到好几秒。
        inbox: Queue = Queue(maxsize=5000)

        def _consume():
            while True:
                try:
                    msg = inbox.get(timeout=0.5)
                except Empty:
                    continue
                try:
                    core.handle_message(msg)
                except Exception as e:
                    print(f"[warn] 处理弹幕失败：{type(e).__name__}: {e}",
                          file=sys.stderr, flush=True)

        threading.Thread(target=_consume, daemon=True, name="agent-worker").start()
        listener.on_message(lambda m: (not inbox.full()) and inbox.put_nowait(m))
        # 采集器起不来不能把看板一起带走。浏览器超时、Edge 被占、房间下播
        # 这些都不是「程序坏了」，看板照样该能打开——用户至少能看到状态。
        try:
            listener.start()
            print(f"[live] {cfg.platform} 监听 {cfg.room_id}")
        except Exception as e:
            print(f"[error] 采集器启动失败：{type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)
            print(f"[error] 看板仍在运行，但收不到弹幕。地址：{url}", flush=True)

    # 运行中换直播间：终端里直接输入新的地址/房间号回车，看板跟着切
    if listener is not None:
        def _apply_room(raw: str) -> None:
            raw = (raw or "").strip().strip('"').strip("'")
            if not raw:
                return
            plat = detect_platform(raw) or cfg.platform
            if plat != cfg.platform:
                print(f"[room] 这是 {plat} 的链接，当前采集器是 {cfg.platform}，"
                      f"跨平台请重启进程", flush=True)
                return
            if not hasattr(listener, "switch_room"):
                print("[room] 当前采集器不支持热切换，请重启", flush=True)
                return
            cfg.room_id = raw
            try:
                cfg.save()
            except Exception:
                pass
            commerce = core.set_room(raw)
            listener.switch_room(raw)
            print(f"[room] 已切到：{_room_url(raw, cfg.platform) or raw}"
                  f" | 商品上下文：{'开' if commerce else '关'}", flush=True)

        def _stdin_loop() -> None:
            try:
                for line in sys.stdin:
                    s = line.strip()
                    if not s:
                        continue
                    if s.lower() in ("q", "quit", "exit"):
                        print("[room] 收到退出指令", flush=True)
                        stop.set()
                        break
                    _apply_room(s)
            except Exception:
                pass

        threading.Thread(target=_stdin_loop, daemon=True, name="room-switch").start()
        print("[room] 换直播间：直接输入新的地址/房间号并回车；输入 q 退出", flush=True)

    if args.test_send and listener is not None:
        def _one_test_send() -> None:
            page = None
            for _ in range(60):
                page = getattr(listener, "page", None)
                if page is not None:
                    break
                time.sleep(1)
            # 等输入框真正渲染出来（直播间首屏要加载十来秒）
            el = None
            for _ in range(40):
                if page is None:
                    break
                try:
                    el = core.sender._find_input(page)
                except Exception:
                    el = None
                if el is not None:
                    break
                time.sleep(1)
            res = core.sender.send(args.test_send, page=page)
            print(f"[test-send] 输入框={'有' if el is not None else '无'} "
                  f"ok={res.ok} result={res.result} detail={res.detail}", flush=True)

        threading.Thread(target=_one_test_send, daemon=True, name="test-send").start()

    # 链接再打一遍在最末尾：终端里往上翻很难，最后一行才是会一直停在眼前的。
    print(f"\n>>> 中控台地址（复制到浏览器）：{url}\n", flush=True)

    t0 = time.time()
    dead_noted = False
    try:
        while not stop.is_set():
            time.sleep(0.5)
            if listener is not None and not dead_noted and time.time() - t0 > 20:
                if not getattr(listener, "running", True):
                    dead_noted = True
                    print(f"\n[warn] 采集线程已停止，看板在跑但收不到弹幕。"
                          f"\n[warn] 多半是浏览器没起来或房间已下播，看下上面的 stderr。"
                          f"\n[warn] 看板：{url}\n", flush=True)
            if args.duration and time.time() - t0 > args.duration:
                break
    except KeyboardInterrupt:
        print("\n[exit] 收到 Ctrl+C")
    finally:
        stop.set()
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass
        server.stop()
        if audit is not None:
            audit.close()

    s = core.metrics.summary()
    print(f"\n[summary] 总弹幕 {s['total_msgs']} · 需回 {s['need_reply']} · "
          f"已答 {s['answered']} · 自动应答率 "
          f"{('%.1f%%' % s['auto_reply_rate']) if s['auto_reply_rate'] is not None else '—'}")
    if cfg.send.mode == "shadow":
        print(f"[summary] 拟答 {s['drafted']} · 拟应答率 "
              f"{('%.1f%%' % s['draft_rate']) if s['draft_rate'] is not None else '—'}"
              f"（只读模式：真发 0 条）")
    print(f"[summary] 延迟 p50 {s['lat_p50']}ms / p95 {s['lat_p95']}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
