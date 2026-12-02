# -*- coding: utf-8 -*-
"""把弹幕监听、Agent 流水线、看板拼起来。

两种模式：
  --demo      假弹幕跑一遍（不用浏览器，答辩演示/调参用）
  默认        真连直播间
"""

from __future__ import annotations

import argparse
import random
import sys
import threading
import time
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


# ---------------------------------------------------------------- 组装

def build(cfg: Config, page_provider=None, llm=None, seed=None,
          audit=None, max_sends: int = 0) -> tuple[AgentCore, StatsHub]:
    core = AgentCore(cfg, llm=llm, seed=seed, audit=audit, max_sends=max_sends)
    core.page_provider = page_provider
    live = LiveStats(page_provider=page_provider, platform=cfg.platform)
    biz = SimulatedBusiness(seed=seed)
    hub = StatsHub(live, biz)
    return core, hub


def make_state_fn(core: AgentCore, hub: StatsHub, cfg: Config, listener=None):
    def get_state() -> dict:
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
        return {"ok": True, "paused": core.paused}
    return on_control


# ---------------------------------------------------------------- 入口

_MODE_CN = {
    "shadow": "只读，生成但不发送",
    "dry_run": "演练，只上屏不发送",
    "live": "真实发送",
}

_PLATFORM_CN = {"kuaishou": "快手", "douyin": "抖音"}


def _banner(url: str, cfg, audit=None) -> None:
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
    ]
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
    print("  改直播间：Ctrl+C 停掉，重新运行 python start.py 房间号", flush=True)
    print("  按 Ctrl+C 停止", flush=True)
    print(bar + "\n", flush=True)


def _disp_width(s: str) -> int:
    """按终端显示宽度算（中文占两格），否则框线对不齐。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(s))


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
    ap.add_argument("--max-sends", type=int, default=0,
                    help="测试用：实际发送成功达到该条数后不再发送（0=不限制）")
    ap.add_argument("--shadow", action="store_true",
                    help="只读模式：生成话术但不发送（审核期/别人直播间用）")
    ap.add_argument("--ask-room", action="store_true",
                    help="启动前先提示输入房间号（不传房间号参数时默认就会问）")
    ap.add_argument("--no-ask", action="store_true",
                    help="不提示，直接用命令行参数或配置里的房间（后台/定时启动用）")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--audit", default=None,
                    help="审计 CSV 路径，默认 agent/data/audit_<时间>.csv")
    ap.add_argument("--no-audit", action="store_true", help="不写审计文件")
    args = ap.parse_args(argv)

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

    if args.demo:
        core, hub = build(cfg, page_provider=None, llm=llm, seed=7, audit=audit,
                          max_sends=args.max_sends)
        print("[demo] 假弹幕演示模式，不连接浏览器")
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

        listener = DanmakuListener(room=cfg.room_id, headless=args.headless,
                                   user_data=user_data, verbose=True)
        if source == "ws":
            print(f"[live] 弹幕来源：WS 旁路，浏览器配置 {user_data}")

        def page_provider():
            return getattr(listener, "page", None)

        core, hub = build(cfg, page_provider=page_provider, llm=llm, audit=audit,
                          max_sends=args.max_sends)
        if source == "ws":
            # 在线/点赞从 WS 帧里取，后台统计线程不要再碰页面
            hub.live.page_provider = None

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
        listener.start()
        print(f"[live] {cfg.platform} 监听 {cfg.room_id}")

    server = ConsoleServer(make_state_fn(core, hub, cfg, listener), make_control_fn(core),
                           port=cfg.http_port).start()
    url = server.url
    _banner(url, cfg, audit)

    if not args.no_open:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass

    if args.demo:
        t = threading.Thread(target=demo_feed,
                             args=(core, "mixed", args.demo_speed, stop),
                             daemon=True, name="demo-feed")
        t.start()

    t0 = time.time()
    try:
        while not stop.is_set():
            time.sleep(0.5)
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
