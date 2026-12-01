# -*- coding: utf-8 -*-
"""
抖音直播间实时弹幕词云。

挂在 DanmakuListener 上，隔几秒把「最近 N 分钟」的弹幕分词、统计词频，
重新渲染一张词云，并且在本机起一个网页让你直接看——不用手动刷新。

用法
----
    # 最省事：默认房间、默认端口 8901（在项目根目录运行）
    python -m douyin.live_wordcloud

    # 指定房间 / 端口 / 只看最近 3 分钟 / 每 2 秒重算
    python -m douyin.live_wordcloud 871442823764 --http 8901 --window 180 --refresh 2

    # 不开网页，只把词云图片丢到磁盘（--http 0 关掉服务）
    python -m douyin.live_wordcloud --http 0 --save wc.png

打开 http://127.0.0.1:8901 就是实时词云。

原理
----
1. DanmakuListener 回调拿到每条弹幕 → jieba 分词 → 过滤停用词/单字/纯数字
2. 维护一个按时间滑动的 Counter：新词 +1，过期的词 -1（不用每次全量重算）
3. 后台线程每 refresh 秒把当前 Counter 画成 PNG 放进内存
4. HTTP 线程把 PNG 发出去，网页那边定时拉新图
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import threading
import time
import warnings
from collections import Counter, deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# jieba 在 3.14 下会刷一堆 SyntaxWarning，先压掉再导入
warnings.filterwarnings("ignore", category=SyntaxWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import jieba                     # noqa: E402
from wordcloud import WordCloud  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

try:
    from douyin.douyin_danmaku import DEFAULT_ROOM, Danmaku, DanmakuListener
except ModuleNotFoundError:      # 直接在 douyin/ 里运行才会走到
    sys.stderr.write(
        "[FATAL] 找不到 douyin.douyin_danmaku，请在项目根目录运行："
        "python -m douyin.live_wordcloud\n")
    raise SystemExit(1)

# ================================================================ 配置

# 词云统计的时间窗（秒）：只看最近 5 分钟的弹幕
WINDOW_SEC = 300

# 每隔多少秒重画一次
REFRESH_SEC = 3.0

# 词云里最多放多少个词
MAX_WORDS = 150

# 图片尺寸
IMG_W, IMG_H = 1000, 620

# 背景色（深色，直播大屏上用）
BG_COLOR = "#12141c"

# 配色（wordcloud 的 colormap 名）
COLORMAP = "Spectral"

# 中文字体候选（按顺序找第一个存在的）
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",      # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",    # 黑体
    r"C:\Windows\Fonts\simsun.ttc",    # 宋体
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]

# 只统计这几类弹幕（进场/送礼那些不是「内容」，掺进来全是「来了」）
USE_KINDS = ("chat",)

# 停用词：虚词、口头语、直播间的套话
STOPWORDS = set("""
的 了 是 我 你 他 她 它 们 这 那 就 也 都 还 又 很 太 好 吧 啊 呀 吗 呢 哦 嗯 哈 嘛 呗 咯
一个 一下 这个 那个 这样 那样 什么 怎么 为什么 是不是 有没有 可以 不是 就是 没有 还是
但是 因为 所以 然后 而且 如果 虽然 已经 现在 时候 自己 感觉 觉得 知道 看到 听到 想要
主播 直播 关注 点点 左上角 右下角 小黄车 购物车 下单 拍了 链接 商品 价格 多少钱
来了 欢迎 谢谢 感谢 老板 大哥 姐姐 哥哥 兄弟 家人 宝贝 姐妹们 老铁 家人们
哈哈 哈哈哈 哈哈哈哈 嘿嘿 呵呵 嘻嘻 笑死 笑死我了 真的 确实 的确 有点 一点 一直 一样
只是 刚才 刚刚 这么 那么 还给 以前 以后 不过 不是 你们 我们 他们 咱们 人家 别人
还能 不能 不会 可能 应该 好像 似乎 反正 其实 本来 居然 竟然 果然 到底 究竟
一次 两个 三个 几个 好多 多少 非常 特别 真的 绝对 完全 简直 基本 差不多
这种 那种 哪个 哪里 这里 那里 上面 下面 里面 外面 前面 后面
说 说啥 说的 看 看到 看着 听懂 明白 意思 东西 事情 问题 情况
""".split())

# ================================================================ 词频统计


class WordStats:
    """滑动窗口词频。新词进来 +1，老的过期 -1，不用每次重算。"""

    def __init__(self, window_sec: float = WINDOW_SEC):
        self.window_sec = window_sec
        self._events: deque[tuple[float, list[str]]] = deque()   # (时间戳, 词列表)
        self._counter: Counter = Counter()
        self._lock = threading.Lock()
        self.total_msg = 0
        self.total_token = 0

    # ---------------- 分词

    @staticmethod
    def tokenize(text: str) -> list[str]:
        if not text:
            return []
        # 去掉 @xxx、表情占位、链接
        text = re.sub(r"@\S+", " ", text)
        text = re.sub(r"https?://\S+", " ", text)
        out = []
        for w in jieba.cut(text):
            w = w.strip()
            if len(w) < 2:                      # 单字基本是噪音
                continue
            if w.isdigit():                     # 纯数字
                continue
            if w.lower() in STOPWORDS:
                continue
            if not re.search(r"[\u4e00-\u9fa5a-zA-Z]", w):
                continue
            out.append(w)
        return out

    # ---------------- 写入

    def feed(self, msg: Danmaku) -> None:
        if msg.kind not in USE_KINDS:
            return
        tokens = self.tokenize(msg.content)
        if not tokens:
            return
        now = time.time()
        with self._lock:
            self._events.append((now, tokens))
            self._counter.update(tokens)
            self.total_msg += 1
            self.total_token += len(tokens)
            self._evict(now)

    def feed_text(self, text: str, kind: str = "chat") -> None:
        """不开浏览器也能喂数据（测试/回放用）。"""
        msg = Danmaku(ts="", epoch_ms=int(time.time() * 1000), room_id="",
                      msg_id="", kind=kind, nickname="", content=text,
                      raw=text, latency_ms=0)
        self.feed(msg)

    def _evict(self, now: float) -> None:
        deadline = now - self.window_sec
        while self._events and self._events[0][0] < deadline:
            _, tokens = self._events.popleft()
            for t in tokens:
                self._counter[t] -= 1
                if self._counter[t] <= 0:
                    del self._counter[t]

    # ---------------- 读取

    def top(self, n: int = MAX_WORDS) -> list[tuple[str, int]]:
        now = time.time()
        with self._lock:
            self._evict(now)
            return self._counter.most_common(n)

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._counter)


# ================================================================ 渲染


def find_font() -> str | None:
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def render_wordcloud(pairs: list[tuple[str, int]], font_path: str | None,
                     width: int = IMG_W, height: int = IMG_H) -> bytes:
    """把 (词, 权重) 画成 PNG 字节。词太少时给一张占位图。"""
    if not pairs:
        return _placeholder("弹幕还不够，再等等……", font_path, width, height)

    freq = dict(pairs)
    try:
        wc = WordCloud(
            font_path=font_path,
            width=width,
            height=height,
            background_color=BG_COLOR,
            colormap=COLORMAP,
            max_words=len(freq),
            prefer_horizontal=0.9,
            relative_scaling=0.45,
            min_font_size=12,
            margin=4,
            random_state=None,       # 每次重新排布，动起来更有"活着"的感觉
        ).generate_from_frequencies(freq)
        img = wc.to_image()
    except Exception as e:
        return _placeholder(f"渲染失败：{e}", font_path, width, height)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _placeholder(text: str, font_path: str | None, width: int, height: int) -> bytes:
    img = Image.new("RGB", (width, height), BG_COLOR)
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype(font_path, 34) if font_path else ImageFont.load_default()
    except Exception:
        font = ImageFont.load_default()
    bbox = d.textbbox((0, 0), text, font=font)
    x = (width - (bbox[2] - bbox[0])) // 2
    y = (height - (bbox[3] - bbox[1])) // 2
    d.text((x, y), text, font=font, fill="#5a6072")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class Renderer:
    """后台线程定时重画；HTTP 线程只读 latest_png。"""

    def __init__(self, stats: WordStats, font_path: str | None,
                 refresh: float = REFRESH_SEC, max_words: int = MAX_WORDS):
        self.stats = stats
        self.font_path = font_path
        self.refresh = refresh
        self.max_words = max_words
        self._png = render_wordcloud([], font_path)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._version = 0
        self.last_pairs: list[tuple[str, int]] = []
        self.renders = 0

    @property
    def png(self) -> bytes:
        with self._lock:
            return self._png

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def start(self) -> "Renderer":
        self._thread = threading.Thread(target=self._loop, name="wc-render", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop.is_set():
            pairs = self.stats.top(self.max_words)
            png = render_wordcloud(pairs, self.font_path)
            with self._lock:
                self._png = png
                self._version += 1
                self.last_pairs = pairs
            self.renders += 1
            self._stop.wait(self.refresh)


# ================================================================ 网页

PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{room} · 实时弹幕词云</title>
<style>
  html,body {{ margin:0; height:100%; background:#0d0f15; color:#c9d1d9;
    font-family: "Microsoft YaHei", system-ui, sans-serif; }}
  .wrap {{ display:flex; flex-direction:column; height:100%; }}
  header {{ padding:10px 16px; display:flex; gap:18px; align-items:baseline;
    border-bottom:1px solid #1e2230; font-size:13px; }}
  header b {{ color:#e6edf3; font-size:15px; }}
  .dim {{ color:#6e7681; }}
  .stage {{ flex:1; display:flex; min-height:0; }}
  .imgbox {{ flex:1; display:flex; align-items:center; justify-content:center;
    padding:8px; min-width:0; }}
  img {{ max-width:100%; max-height:100%; object-fit:contain;
    border-radius:8px; }}
  aside {{ width:240px; border-left:1px solid #1e2230; padding:10px 12px;
    overflow-y:auto; font-size:12px; }}
  aside h3 {{ margin:0 0 8px; font-size:12px; color:#6e7681; font-weight:400; }}
  .row {{ display:flex; justify-content:space-between; padding:3px 0;
    border-bottom:1px solid #171a24; }}
  .row span:last-child {{ color:#58a6ff; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <b id="room">房间 {room}</b>
    <span class="dim">最近 {win} 秒</span>
    <span class="dim">弹幕 <span id="msg">0</span> 条</span>
    <span class="dim">词量 <span id="kinds">0</span></span>
    <span class="dim" id="upd">—</span>
  </header>
  <div class="stage">
    <div class="imgbox"><img id="wc" alt="wordcloud"></div>
    <aside>
      <h3>TOP 词</h3>
      <div id="top"></div>
    </aside>
  </div>
</div>
<script>
let v = -1;
async function tick() {{
  try {{
    const r = await fetch('/api/state?v=' + v, {{cache:'no-store'}});
    if (r.status === 200) {{
      const s = await r.json();
      v = s.version;
      document.getElementById('wc').src = '/wc.png?v=' + s.version;
      document.getElementById('msg').textContent = s.msg;
      document.getElementById('kinds').textContent = s.words;
      document.getElementById('upd').textContent = '更新于 ' + s.at;
      document.getElementById('top').innerHTML = s.top.map(
        ([w, c]) => `<div class="row"><span>${{w}}</span><span>${{c}}</span></div>`
      ).join('');
    }}
  }} catch (e) {{}}
  setTimeout(tick, 1000);
}}
tick();
</script>
</body>
</html>
"""


def serve(stats: WordStats, renderer: Renderer, room: str, port: int,
          window: float) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

        def _send(self, body: bytes, ctype: str, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                html = PAGE.format(room=room, win=int(window))
                self._send(html.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/wc.png":
                self._send(renderer.png, "image/png")
            elif u.path == "/api/top":
                q = parse_qs(u.query)
                n = int(q.get("n", ["50"])[0])
                self._send(json.dumps(stats.top(n), ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            elif u.path == "/api/state":
                q = parse_qs(u.query)
                since = int(q.get("v", ["-1"])[0])
                if since == renderer.version:
                    self._send(b"", "text/plain", code=304)
                    return
                state = {
                    "version": renderer.version,
                    "msg": stats.total_msg,
                    "words": stats.size,
                    "at": datetime.now().strftime("%H:%M:%S"),
                    "top": renderer.last_pairs[:30],
                }
                self._send(json.dumps(state, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            else:
                self._send(b"not found", "text/plain", code=404)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            et = sys.exc_info()[0]
            if et and issubclass(et, (ConnectionError, OSError)):
                return
            super().handle_error(request, client_address)

    srv = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, name="wc-http", daemon=True).start()
    return srv


# ================================================================ 主流程


def main() -> int:
    ap = argparse.ArgumentParser(description="抖音直播间实时弹幕词云")
    ap.add_argument("room", nargs="?", default=DEFAULT_ROOM,
                    help=f"直播间号或网址，默认 {DEFAULT_ROOM}")
    ap.add_argument("--http", type=int, default=8901, help="网页端口，0=不开")
    ap.add_argument("--window", type=float, default=WINDOW_SEC, help="统计时间窗（秒）")
    ap.add_argument("--refresh", type=float, default=REFRESH_SEC, help="重画间隔（秒）")
    ap.add_argument("--max-words", type=int, default=MAX_WORDS, help="最多几个词")
    ap.add_argument("--save", default=None, help="额外把最新一张图存到这个路径")
    ap.add_argument("--save-every", type=float, default=0,
                    help="每多少秒存一次图（0=只在退出时存一次）")
    ap.add_argument("--duration", type=float, default=0, help="跑多久（秒），0=一直跑")
    ap.add_argument("--headless", action="store_true", help="无头 Chrome")
    ap.add_argument("--user-data", default=None, help="Chrome 用户目录")
    ap.add_argument("--demo", action="store_true",
                    help="不连直播间，用内置假弹幕演示词云效果")
    args = ap.parse_args()

    font_path = find_font()
    if font_path is None:
        sys.stderr.write("[warn] 没找到中文字体，词云里的中文会是方块。\n")
    else:
        print(f"字体：{font_path}")

    stats = WordStats(window_sec=args.window)
    renderer = Renderer(stats, font_path, refresh=args.refresh,
                        max_words=args.max_words).start()

    listener: DanmakuListener | None = None
    if args.demo:
        _run_demo(stats)
        print("演示模式：已灌入假弹幕")
    else:
        listener = DanmakuListener(room=args.room, headless=args.headless,
                                   user_data=args.user_data, verbose=False)
        listener.on_message(stats.feed)
        listener.start()
        print(f"监听直播间 {args.room}")

    if args.http:
        serve(stats, renderer, args.room, args.http, args.window)
        print(f"打开 http://127.0.0.1:{args.http} 看实时词云")

    t0 = time.time()
    last_save = 0.0
    last_report = t0          # 起点对齐，否则第一次判断就立刻成立
    try:
        while True:
            time.sleep(1.0)
            now = time.time()
            if args.duration and now - t0 >= args.duration:
                break
            if args.save and args.save_every and now - last_save >= args.save_every:
                last_save = now
                with open(args.save, "wb") as f:
                    f.write(renderer.png)
            if now - last_report >= 15:              # 每 15 秒报一次
                last_report = now
                top = renderer.last_pairs[:8]
                if top:
                    print("TOP:", "  ".join(f"{w}({c})" for w, c in top), flush=True)
                else:
                    print(f"TOP: (还没有词，已收到 {stats.total_msg} 条弹幕)", flush=True)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，收尾……")
    finally:
        renderer.stop()
        if listener:
            listener.stop()
        if args.save:
            with open(args.save, "wb") as f:
                f.write(renderer.png)
            print(f"词云已存到 {os.path.abspath(args.save)}")
    print(f"共处理 {stats.total_msg} 条弹幕，{stats.total_token} 个词，重画 {renderer.renders} 次")
    return 0


DEMO_LINES = """
这把稳了 主播这个操作太秀了 怎么打的 我也想学 求教学
这波反杀漂亮 刚才那个闪现 看呆了我 太强了
多少钱 链接在哪 有优惠吗 什么时候上架 想要
主播声音好听 关注了 第一次来 每天都在看 老粉了
这游戏画面不错 手机能玩吗 配置要求高不高
福袋抽起来 中奖了吗 我抽到了 谢谢主播
打成这样还不如我 对面太菜了 这个英雄好难玩
主播别急 慢慢来 下一把肯定赢 加油
""".strip().splitlines()


def _run_demo(stats: WordStats) -> None:
    """灌一批假弹幕，方便不连直播间也能看效果。"""
    for line in DEMO_LINES:
        for part in line.split():
            stats.feed_text(part * 3)
    for i in range(3):
        stats.feed_text("主播这个操作太秀了 怎么打的 求教学")
        stats.feed_text("多少钱 链接在哪 有优惠吗")
        stats.feed_text("这波反杀漂亮 刚才那个闪现 太强了")


if __name__ == "__main__":
    sys.exit(main())
