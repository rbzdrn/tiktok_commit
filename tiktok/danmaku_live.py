"""实时弹幕监看：终端滚动 + 网页视图。

跟 kuaishou/kuaishou_danmaku.py 的分工要说清楚：
- `kuaishou/kuaishou_danmaku.py` 是**库**，它只负责把 DOM 里的弹幕变成 Danmaku 对象，
  不关心你怎么用（Agent 拿去分类、这里拿去显示）。
- 本文件是**看**的东西：把弹幕一条条打在终端上，同时起个网页，
  手机上也能看。不分类、不回话、不做任何判断。

为什么要单独做这个：调试意图分类的时候，得先确认"弹幕到底有没有进来、
内容对不对、延迟多少"。以前只能翻 CSV，滞后得难受。

用法：
    python danmaku_live.py                          # 用默认房间
    python danmaku_live.py "https://live.kuaishou.com/u/Ty66699987"
    python danmaku_live.py Ty66699987 --http 8903   # 同时开网页
    python danmaku_live.py "https://live.douyin.com/213378626117"  # 按地址自动选平台
    python danmaku_live.py --demo                   # 假弹幕，不启动浏览器
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from danmaku_base import CsvSink, Danmaku, detect_platform

DEFAULT_HTTP = 8903

# ---------------------------------------------------------------- 终端颜色

ANSI = {
    "reset": "\033[0m",
    "dim": "\033[2m",
    "bold": "\033[1m",
    "gray": "\033[90m",
    "red": "\033[91m",
    "green": "\033[92m",
    "yellow": "\033[93m",
    "blue": "\033[94m",
    "magenta": "\033[95m",
    "cyan": "\033[96m",
    "white": "\033[97m",
}

# 消息类型 → 颜色。聊天是主角给亮色，其余压暗，免得进场刷屏盖住真问题。
KIND_COLOR = {
    "chat": "white",
    "enter": "gray",
    "like": "magenta",
    "gift": "yellow",
    "follow": "cyan",
    "system": "blue",
    "unknown": "dim",
}

# 房间状态 → 中文。0 条弹幕时这行是唯一能解释「为什么没动静」的东西。
STATE_CN = {
    "ok": "正常",
    "ended": "直播间已结束",
    "throttled": "被限流",
    "stalled": "视频卡住",
}


def _enable_ansi() -> bool:
    """Windows 终端默认不认 ANSI 转义，得主动开 VT。

    返回是否可以上色。重定向到文件时不能上色——否则导出的日志里全是乱码转义。
    """
    if not sys.stdout.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if not k.GetConsoleMode(h, ctypes.byref(mode)):
                return False
            k.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            return True
        except Exception:
            return False
    return True


class Term:
    """终端上色。没开启时所有方法退化成原文，调用方不用写 if。"""

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def paint(self, text: str, color: str) -> str:
        if not self.enabled or not color:
            return text
        code = ANSI.get(color, "")
        if not code:
            return text
        return f"{code}{text}{ANSI['reset']}"


# ---------------------------------------------------------------- 速率计

class Rate:
    """滚动速率：最近 N 秒进来了多少条 → 条/分。

    为什么不用「总数/运行时长」：开播前十分钟没人的房间，平均值会一直难看，
    就算后面突然涌进来也看不出来。要的是"现在有多热"。

    分母的坑：刚启动时窗口没填满，拿满窗口当分母会把速率低报好几倍
    （实测 11 秒进来 26 条，显示 26 条/分，实际是 133）。所以分母取
    「窗口长度」和「第一条消息到现在」里较小的那个。
    """

    def __init__(self, window_sec: float = 60.0):
        self.window = window_sec
        self._ts: deque[float] = deque()
        self._first: float | None = None

    def hit(self) -> None:
        now = time.time()
        if self._first is None:
            self._first = now
        self._ts.append(now)
        self._trim(now)

    def _trim(self, now: float) -> None:
        while self._ts and now - self._ts[0] > self.window:
            self._ts.popleft()

    def count(self) -> int:
        self._trim(time.time())
        return len(self._ts)

    def per_minute(self) -> float:
        now = time.time()
        self._trim(now)
        if not self._ts or self._first is None:
            return 0.0
        span = min(self.window, now - self._first)
        if span < 1.0:
            span = 1.0
        return len(self._ts) / span * 60


# ---------------------------------------------------------------- 网页

PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>实时弹幕</title>
<style>
  :root{--bg:#0d1017;--panel:#141a24;--line:#1e2635;--txt:#dfe6f2;
        --dim:#7e8ca6;--chat:#dfe6f2;--enter:#5c6879;--gift:#ffc857;
        --like:#b6a6ff;--sys:#6c9bff;--bad:#ff5d6c;}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);
       font:14px/1.5 "Microsoft YaHei",system-ui,sans-serif}
  header{position:sticky;top:0;z-index:2;background:rgba(13,16,23,.94);
         backdrop-filter:blur(8px);border-bottom:1px solid var(--line);
         padding:10px 14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  h1{font-size:15px;margin:0;font-weight:600;letter-spacing:.3px}
  .pill{font-size:11px;padding:2px 8px;border-radius:999px;
        background:#1b2331;color:var(--dim);white-space:nowrap}
  .pill.on{background:rgba(56,211,159,.15);color:#38d39f}
  .pill.warn{background:rgba(255,93,108,.14);color:var(--bad)}
  .spacer{flex:1}
  #rate{font-variant-numeric:tabular-nums;font-weight:600}
  main{padding:10px 14px 40px;max-width:1100px;margin:0 auto}
  .row{display:flex;gap:9px;padding:5px 8px;border-radius:6px;
       align-items:baseline;border-left:2px solid transparent}
  .row:nth-child(odd){background:rgba(255,255,255,.014)}
  .row.new{animation:hl 1.2s ease-out}
  @keyframes hl{from{background:rgba(90,140,255,.16)}to{background:transparent}}
  .t{color:var(--dim);font-size:11px;font-variant-numeric:tabular-nums;flex:none}
  .k{font-size:10px;padding:0 5px;border-radius:3px;flex:none;
     background:#1b2331;color:var(--dim);text-transform:uppercase}
  .n{color:#8fb8ff;font-weight:600;flex:none;max-width:150px;
     overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .c{flex:1;word-break:break-word}
  .lat{color:#4d5769;font-size:11px;flex:none;font-variant-numeric:tabular-nums}
  .row.enter{border-left-color:#2a3346;opacity:.62}
  .row.enter .c{color:var(--enter)}
  .row.gift{border-left-color:var(--gift)}
  .row.gift .c{color:var(--gift)}
  .row.like{border-left-color:#6b5fb0}
  .row.like .c{color:var(--like)}
  .row.system{border-left-color:var(--sys)}
  .row.system .c{color:var(--sys)}
  .empty{color:var(--dim);text-align:center;padding:60px 0}
  footer{position:fixed;left:0;right:0;bottom:0;background:rgba(13,16,23,.94);
         border-top:1px solid var(--line);padding:6px 14px;font-size:11px;
         color:var(--dim);display:flex;gap:14px}
</style></head>
<body>
<header>
  <h1>实时弹幕</h1>
  <span class="pill" id="room">—</span>
  <span class="pill" id="conn">连接中</span>
  <span class="pill" id="state" style="display:none"></span>
  <span class="pill" id="uptime">0s</span>
  <span class="spacer"></span>
  <span class="pill" id="rate">0.0 条/分</span>
  <span class="pill" id="total">0 条</span>
</header>
<main id="list"><div class="empty">等弹幕…</div></main>
<footer>
  <span id="kinds">—</span>
  <span id="latency">延迟 —</span>
</footer>
<script>
let last = 0, first = true;
function esc(s){ return (s===null||s===undefined?'':String(s))
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function dur(s){ s=Math.floor(s||0);
  if(s<60) return s+'s';
  if(s<3600) return Math.floor(s/60)+'m';
  return Math.floor(s/3600)+'h'; }
const KIND_CN={chat:'说',enter:'进',like:'赞',gift:'礼',follow:'关',system:'系',unknown:'?'};
const STATE_CN={ok:'正常',ended:'直播间已结束',throttled:'被限流',stalled:'视频卡住'};

async function tick(){
  try{
    const r = await fetch('/api/items?since='+last, {cache:'no-store'});
    if(!r.ok) throw 0;
    const d = await r.json();
    const list = document.getElementById('list');
    if(first && d.items.length){ list.innerHTML=''; first=false; }
    for(const it of d.items){
      const div = document.createElement('div');
      div.className = 'row ' + (it.kind||'unknown') + ' new';
      div.innerHTML =
        '<span class="t">' + esc(it.ts) + '</span>' +
        '<span class="k">' + (KIND_CN[it.kind]||it.kind) + '</span>' +
        '<span class="n">' + esc(it.nickname||'-') + '</span>' +
        '<span class="c">' + esc(it.content||'') + '</span>' +
        '<span class="lat">' + (it.latency_ms||0) + 'ms</span>';
      list.prepend(div);
      if(it.epoch_ms > last) last = it.epoch_ms;
    }
    // 只保留最近 400 条，再多手机就卡了
    while(list.children.length > 400) list.lastChild.remove();
    document.getElementById('conn').textContent='已连接';
    document.getElementById('conn').className='pill on';
    const s = d.stats || {};
    document.getElementById('room').textContent = (s.room||'—');
    document.getElementById('uptime').textContent = '运行 ' + dur(s.uptime_s);
    document.getElementById('total').textContent = (s.total||0) + ' 条';
    document.getElementById('rate').textContent =
      (s.rate||0).toFixed(1) + ' 条/分';
    // 0 条的时候，这一格才说明白到底怎么了（下播 / 限流 / 卡住）
    const st = s.state || 'ok';
    const pill = document.getElementById('state');
    if(st === 'ok'){ pill.style.display = 'none'; }
    else {
      pill.style.display = '';
      pill.textContent = STATE_CN[st] || st;
      pill.className = 'pill warn';
    }
    const bk = s.by_kind||{};
    document.getElementById('kinds').textContent =
      Object.keys(bk).map(k=>(KIND_CN[k]||k)+' '+bk[k]).join(' · ') || '—';
    document.getElementById('latency').textContent =
      '延迟 p50 ' + (s.lat_p50||0) + 'ms / p95 ' + (s.lat_p95||0) + 'ms';
  }catch(e){
    document.getElementById('conn').textContent='断线';
    document.getElementById('conn').className='pill warn';
  }
}
function tickRate(){ fetch('/api/rate',{cache:'no-store'})
  .then(r=>r.json()).then(d=>{
    document.getElementById('rate').textContent = d.rate.toFixed(1)+' 条/分';
  }).catch(()=>{}); }
setInterval(tick, 700);
tick();
</script>
</body></html>
"""


def make_handler(store: "Store"):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

        def _json(self, obj) -> None:
            import json
            self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def do_GET(self):
            from urllib.parse import parse_qs, urlparse
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/api/items":
                since = int(q.get("since", ["0"])[0] or 0)
                items = [d.to_dict() for d in store.recent
                         if d.epoch_ms > since][-200:]
                self._json({"items": items, "stats": store.snapshot()})
            elif u.path == "/api/rate":
                self._json({"rate": store.rate.per_minute()})
            elif u.path == "/api/stats":
                self._json(store.snapshot())
            else:
                self._send(404, b'{"error":"not found"}',
                           "application/json; charset=utf-8")

        def handle_one_request(self):
            # 页面每 0.7 秒拉一次，切页/关标签必然留下半截连接。
            # 不吞掉的话 stderr 会刷满 ConnectionResetError 的 traceback。
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError,
                    BrokenPipeError, OSError):
                self.close_connection = True

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys as _sys
        e = _sys.exc_info()[1]
        if isinstance(e, (ConnectionError, OSError)):
            return
        super().handle_error(request, client_address)


# ---------------------------------------------------------------- 存储

class Store:
    """内存里留最近 N 条给网页看，同时记账算速率。"""

    def __init__(self, room: str, recent_max: int = 500, rate_window: float = 60.0):
        self.room = room
        self.recent: deque[Danmaku] = deque(maxlen=recent_max)
        self.rate = Rate(rate_window)
        self.total = 0
        self.by_kind: dict[str, int] = {}
        self.latencies: deque[int] = deque(maxlen=500)
        self.started_at = time.time()
        # 房间状态：ok / ended / throttled / stalled。
        # 「0 条」本身没有信息量，必须能说清是没人说话还是房间没了。
        self.state = "ok"
        self._lock = threading.Lock()

    def add(self, d: Danmaku) -> None:
        with self._lock:
            self.total += 1
            self.by_kind[d.kind] = self.by_kind.get(d.kind, 0) + 1
            self.recent.append(d)
            if d.latency_ms:
                self.latencies.append(d.latency_ms)
            self.rate.hit()

    def _pct(self, p: float) -> int:
        if not self.latencies:
            return 0
        vals = sorted(self.latencies)
        return vals[min(len(vals) - 1, int(round(p / 100 * (len(vals) - 1))))]

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "room": self.room,
                "total": self.total,
                "by_kind": dict(self.by_kind),
                "rate": round(self.rate.per_minute(), 1),
                "uptime_s": round(time.time() - self.started_at, 1),
                "lat_p50": self._pct(50),
                "lat_p95": self._pct(95),
                "state": self.state,
            }


# ---------------------------------------------------------------- 终端视图

class TerminalView:
    """一条弹幕一行，另起线程每秒重画一次状态行。

    为什么状态行要单独线程：弹幕稀疏时（快手 1~3 条/分），
    如果只在收到消息时才刷状态，接手的人会以为程序死了。
    """

    def __init__(self, store: Store, term: Term, only_chat: bool = False):
        self.store = store
        self.term = term
        self.only_chat = only_chat
        self._stop = threading.Event()
        self._last_line = ""
        self._thread: threading.Thread | None = None

    def on_message(self, d: Danmaku) -> None:
        if self.only_chat and d.kind != "chat":
            return
        colors = self.term
        kc = KIND_COLOR.get(d.kind, "white")
        ts = colors.paint(d.ts, "gray")
        kind = colors.paint(f"{d.kind:<7}", kc)
        nick = colors.paint((d.nickname or "-")[:14], "cyan")
        body = colors.paint(d.content or "", kc if d.kind != "enter" else "gray")
        lat = colors.paint(f"{d.latency_ms:>4}ms", "dim")
        print(f"{ts} {kind} {nick}  {body}  {lat}", flush=True)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="term-status")
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(1.0):
            s = self.store.snapshot()
            bk = " ".join(f"{k}:{v}" for k, v in sorted(s["by_kind"].items()))
            warn = ""
            st = s.get("state", "ok")
            if st != "ok":
                warn = f" · ⚠ {STATE_CN.get(st, st)}"
            line = (f"  [{s['uptime_s']:.0f}s] 共 {s['total']} 条 · "
                    f"{s['rate']:.1f} 条/分 · {bk} · "
                    f"延迟 p50 {s['lat_p50']}ms{warn}")
            # 状态行用 \r 原地重画。内容没变就不刷，免得终端历史里全是重复行。
            if line != self._last_line:
                sys.stdout.write("\r" + self.term.paint(line[:200], "dim") + "\033[K")
                sys.stdout.flush()
                self._last_line = line

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        sys.stdout.write("\n")
        sys.stdout.flush()


# ---------------------------------------------------------------- demo

DEMO = [
    ("小饼干", "主播这个多少钱"),
    ("云边喜乐", "主播牛哇"),
    ("路过的人", "200"),
    ("张宇阳", "有没有优惠"),
    ("阴雨天", "上链接了吗"),
    ("夜行者", "这个和别家比怎么样"),
    ("小满", "包邮吗"),
    ("阿七", "[捂脸]"),
]


def demo_feed(store: Store, stop: threading.Event, interval: float = 0.8) -> None:
    """假弹幕只走回调，**不要**在这里再 store.add 一次。

    早先两边都调了 add，同一条被记两次，速率显示翻倍（实测 66 条/分报成 128）。
    """
    import random
    i = 0
    while not stop.is_set():
        nick, body = DEMO[i % len(DEMO)]
        now = datetime.now()
        d = Danmaku(
            ts=now.strftime("%H:%M:%S"),
            epoch_ms=int(now.timestamp() * 1000),
            room_id="demo",
            msg_id=f"demo-{i}",
            kind="chat" if i % 5 else "enter",
            nickname=nick,
            content=body,
            raw=f"{nick}：{body}",
            latency_ms=random.randint(20, 160),
            platform="kuaishou",
        )
        for fn in list(_demo_cbs):
            fn(d)
        i += 1
        time.sleep(max(0.05, interval + random.uniform(-0.3, 0.5)))


_demo_cbs: list = []


# ---------------------------------------------------------------- 入口

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="实时弹幕监看（终端 + 网页）")
    ap.add_argument("room", nargs="?", default=None,
                    help="直播间 URL 或主播 id；不给就用采集器里的默认房间")
    ap.add_argument("--http", type=int, default=DEFAULT_HTTP,
                    help=f"网页端口，0=不开（默认 {DEFAULT_HTTP}）")
    ap.add_argument("--platform", choices=["kuaishou", "douyin"], default=None,
                    help="平台；不传就按房间地址自动判断，认不出用 kuaishou")
    ap.add_argument("--out", default=None, help="同时写 CSV")
    ap.add_argument("--only-chat", action="store_true",
                    help="终端只显示聊天弹幕（进场/点赞不刷屏）")
    ap.add_argument("--headless", action="store_true", help="无头浏览器")
    ap.add_argument("--user-data", default=None, help="Chrome 用户目录")
    ap.add_argument("--demo", action="store_true", help="假弹幕，不启动浏览器")
    ap.add_argument("--no-open", action="store_true", help="不自动开浏览器")
    ap.add_argument("--auto-room", action="store_true",
                    help="从候选列表（room_picker 扫出来的）挑一个弹幕最密的房间")
    ap.add_argument("--scan", action="store_true",
                    help="先扫一遍首页房间再挑（慢，约 20 秒/房）")
    args = ap.parse_args(argv)

    term = Term(_enable_ansi())

    # 平台优先看 --platform，其次看房间地址；裸 id 分不清平台，退回快手。
    platform = args.platform
    if platform is None:
        platform = detect_platform(args.room or "")
        if platform:
            print(term.paint(f"按房间地址识别平台：{platform}", "dim"))

    if platform == "douyin":
        from douyin.douyin_danmaku import DEFAULT_ROOM, DanmakuListener as _L
    else:
        platform = "kuaishou"
        from kuaishou.kuaishou_danmaku import DEFAULT_ROOM, KuaishouListener as _L
    room = args.room or DEFAULT_ROOM

    # 快手直播间开播/下播换得很勤，写死一个房间跑到第二天十有八九是「已结束」。
    # --auto-room 从 room_picker 缓存的候选列表里挑弹幕最密的一个；
    # --scan 会先花几分钟重扫一遍（只在候选全废时才需要）。
    auto_room = (args.auto_room or args.scan) and not args.demo
    if auto_room and platform != "kuaishou":
        # room_picker 扫的是快手首页，拿它给抖音选房只会选出一个快手地址
        print(term.paint("自动选房只支持快手，抖音请直接给房间地址", "yellow"))
        auto_room = False
    if auto_room:
        try:
            from kuaishou import room_picker
            if args.scan:
                print(term.paint("扫描首页房间中（每间约 20 秒）…", "cyan"))
                cands = room_picker.scan(top_n=6, secs=20.0,
                                         headless=args.headless)
                fast = [c for c in cands if (c.get("rate") or 0) > 0]
                if not fast and any(c.get("throttled") for c in cands):
                    print(term.paint("被限流了，扫描结果不可信。等 10~30 分钟再试。",
                                     "red"))
                    return 2
            best = room_picker.pick_fastest()
            if best:
                room = best["url"]
                print(term.paint(
                    f"自动选房 {room}  "
                    f"({best.get('rate', 0):.1f} 条/分) {best.get('title', '')[:24]}",
                    "cyan"))
            else:
                print(term.paint("候选列表是空的，用默认房间", "yellow"))
        except Exception as e:
            print(term.paint(f"自动选房失败（{type(e).__name__}: {e}），用默认房间",
                             "yellow"))

    store = Store(room)
    view = TerminalView(store, term, only_chat=args.only_chat)
    sink = CsvSink(args.out) if args.out else None

    server = None
    if args.http:
        server = Server(("127.0.0.1", args.http), make_handler(store))
        threading.Thread(target=server.serve_forever, daemon=True,
                         name="live-http").start()

    print(term.paint(f"监听 {room}", "bold"))
    if args.http:
        url = f"http://127.0.0.1:{args.http}"
        print(term.paint(f"网页 {url}", "cyan"))
        if not args.no_open:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    stop = threading.Event()
    listener = None

    def on_msg(d: Danmaku) -> None:
        store.add(d)
        view.on_message(d)
        if sink:
            sink.write(d)

    try:
        if args.demo:
            _demo_cbs.append(on_msg)
            view.start()
            t = threading.Thread(target=demo_feed, args=(store, stop), daemon=True)
            t.start()
            while not stop.wait(0.5):
                pass
        else:
            listener = _L(room=room, headless=args.headless,
                          user_data=args.user_data, verbose=True)
            listener.on_message(on_msg)
            listener.start()
            view.start()
            while not stop.wait(0.5):
                # 监听器自己会探房间状态（下播/限流/卡住），搬到 store 上给
                # 终端状态行和 /api/stats 一起看。轮询而不是回调，是因为这个
                # 状态变化频率极低（30 秒才探一次），没必要再开一条通知链路。
                st = getattr(listener, "state", "ok")
                if st != store.state:
                    store.state = st
                if st == "ended":
                    break
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if listener:
            listener.stop()
        view.stop()
        if sink:
            sink.close()
        if server:
            server.shutdown()
        s = store.snapshot()
        print(term.paint(
            f"[done] 共 {s['total']} 条  {s['by_kind']}", "dim"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
