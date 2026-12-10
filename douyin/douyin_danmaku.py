# -*- coding: utf-8 -*-
"""
抖音直播间弹幕实时监听（DOM 方案，不逆向、不签名、不碰 protobuf）。

跟第一版的区别
--------------
第一版是「跑 N 秒，每 0.4 秒批量取一次」的批处理。这一版是常驻监听器：

  * 默认一直挂着跑（--duration 0），Ctrl+C 才停
  * 取数据间隔压到 0.15 秒，并统计每条弹幕从渲染到进 Python 的端到端延迟
  * 提供回调 / 迭代器 / HTTP SSE 三种取数方式，方便直接喂给下游 Agent
  * 页面被刷掉（断流重连、换房）自动重新注入，不中断
  * Python 侧再做一次去重，页面重载不会重复吐老数据
  * 断线、容器消失、直播结束都有检测

原理
----
抖音网页直播间的弹幕是渲染进 DOM 的：容器 `.webcast-chatroom___list` 下
不断插入 `.webcast-chatroom___item` 节点（带 data-id）。用 DrissionPage 驱动
真实 Chrome 打开直播间，注入 MutationObserver 监听节点新增，再解析成结构化记录。

平台改协议不影响，只有改 DOM 结构才会影响。

用法
----
    # 启动入口（推荐；房间地址/参数与下面完全一致）
    python douyin/start.py

    # 也可以当模块跑
    python -m douyin.douyin_danmaku

    # 只跑 5 分钟，同时写 CSV 和 JSONL
    python douyin/start.py --duration 300 --out live.csv --jsonl live.jsonl

    # 起一个本地 HTTP 服务，给下游 Agent 拉数据
    python douyin/start.py --http 8080
    #   GET http://127.0.0.1:8080/danmaku?since=<epoch_ms>  取历史
    #   GET http://127.0.0.1:8080/stream                    SSE 实时推
    #   GET http://127.0.0.1:8080/health                    健康状态

当成库用
--------
    from douyin.douyin_danmaku import DanmakuListener

    mon = DanmakuListener(room="213378626117")

    @mon.on_message
    def handle(msg):          # msg 是 Danmaku
        if msg.kind == "chat":
            print(msg.nickname, msg.content)

    mon.start()               # 非阻塞，后台线程跑
    ...
    mon.stop()
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import queue
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, asdict, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterator

from danmaku_base import launch_page, make_browser_options
from urllib.parse import urlparse, parse_qs

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from DrissionPage import ChromiumOptions, ChromiumPage
    from DrissionPage.errors import ContextLostError, PageDisconnectedError
except ModuleNotFoundError:  # 装错解释器是最常见的原因，给一句能直接照做的提示
    # 这段故意用 ASCII：它要在任何终端编码下都能读
    _py = sys.executable
    sys.stderr.write(
        "\n[FATAL] DrissionPage is not installed in this Python.\n"
        f"  Current interpreter: {_py}\n"
        "  Fix it (pick one):\n"
        "    1) Run with the project venv:\n"
        "         .\\.venv\\Scripts\\python.exe douyin\\start.py\n"
        "    2) Or install it here:\n"
        f'         "{_py}" -m pip install DrissionPage\n'
        "\n"
    )
    raise SystemExit(1)

# ================================================================ 配置
# ★★★ 就在这里填房间号 ★★★
# 直播间网址 https://live.douyin.com/213378626117 里的那串数字。
DEFAULT_ROOM = "213378626117"

# 0 = 一直跑，直到 Ctrl+C
DEFAULT_DURATION = 0

# 输出文件
DEFAULT_OUT = "danmaku.csv"

# 取数据间隔（秒）。越小越实时，但 run_js 往返会吃 CPU；0.1~0.2 是甜区。
DRAIN_INTERVAL = 0.15

# 每多少秒打一次统计
STATS_INTERVAL = 10.0
# ================================================================


# ---------------------------------------------------------------- 数据结构

@dataclass
class Danmaku:
    """一条弹幕/事件。"""
    ts: str                 # 本地时间字符串
    epoch_ms: int           # 本地收到的毫秒时间戳
    room_id: str
    msg_id: str
    kind: str               # chat / enter / follow / gift / like / system / unknown
    nickname: str
    content: str
    raw: str
    latency_ms: int = 0     # 从页面渲染到进 Python 的耗时

    def to_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        return f"[{self.ts}] {self.kind:7s} {self.nickname}: {self.content}"


# ---------------------------------------------------------------- 注入脚本

JS_INSTALL = r"""
(() => {
  if (window.__DYDM && window.__DYDM.installed) return 'already';
  const S = {
    installed: true,
    buf: [],
    seen: new Set(),
    maxSeen: 50000,
    dropped: 0,
    parse(el) {
      const id = el.getAttribute && el.getAttribute('data-id');
      const roomMsg = el.querySelector('.webcast-chatroom__room-message');
      if (roomMsg) {
        return {id: null, html: '', raw: (roomMsg.innerText || '').trim(),
                leaves: [], roomMsg: true};
      }
      const leaves = [];
      const walk = (node) => {
        for (const c of node.childNodes) {
          if (c.nodeType === 3) {
            const t = c.textContent;
            if (t && t.trim()) {
              const p = c.parentElement;
              leaves.push({cls: p ? (p.className || '') : '', text: t});
            }
          } else if (c.nodeType === 1) {
            if (c.tagName === 'IMG') {
              // 表情是 <img>，alt 里才是文字（"[捂脸]" 这种）。不取 alt 的话
              // 纯表情弹幕会变成「只有昵称、正文为空」，接着被整条丢掉。
              const alt = (c.getAttribute('alt') || '').trim();
              if (alt) leaves.push({cls: c.className || '', text: alt});
            } else {
              walk(c);
            }
          }
        }
      };
      walk(el);
      let raw = (el.innerText || '').replace(/\u00a0/g, ' ').trim();
      if (!raw) {
        // 进场/关注/送礼这类消息渲染在浮层里，innerText 可能是空的，
        // 但叶子文本节点是有内容的，退回去用叶子拼。
        raw = leaves.map(l => l.text).join('')
                    .replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim();
      }
      return {id: id, html: '', raw: raw, leaves: leaves, roomMsg: false};
    },
    push(node) {
      if (!node || node.nodeType !== 1) return;
      let el = node;
      if (!el.className || String(el.className).indexOf('webcast-chatroom___item') < 0) {
        const inner = node.querySelector ? node.querySelector('[class*="webcast-chatroom___item"]') : null;
        if (!inner) return;
        el = inner;
      }
      const rec = S.parse(el);
      const key = rec.id || ('h:' + rec.raw.slice(0, 60));
      if (!key || S.seen.has(key)) return;
      S.seen.add(key);
      if (S.seen.size > S.maxSeen) S.seen.clear();
      rec.t = Date.now();          // 捕获时刻，用来算端到端延迟
      S.buf.push(rec);
      if (S.buf.length > 4000) {   // 下游卡住时丢最老的，别撑爆内存
        S.dropped += S.buf.splice(0, 2000).length;
      }
    },
    observe(root) {
      if (root.__dyobs) return;
      root.__dyobs = new MutationObserver(muts => {
        for (const m of muts) {
          for (const n of m.addedNodes) S.push(n);
        }
      });
      root.__dyobs.observe(root, {childList: true, subtree: true});
    },
    attachAll() {
      document.querySelectorAll("[class*='webcast-chatroom___list']").forEach(r => S.observe(r));
      document.querySelectorAll("[class*='webcast-chatroom']").forEach(r => S.observe(r));
      return document.querySelectorAll("[class*='webcast-chatroom___list']").length;
    },
    drain() {
      const b = S.buf; S.buf = [];
      const d = S.dropped; S.dropped = 0;
      return {items: b, dropped: d};
    }
  };
  window.__DYDM = S;
  S.attachAll();
  // 兜底：容器可能稍后才渲染，定期补挂 + 扫描已有节点
  window.__DYDM_TIMER = setInterval(() => {
    S.attachAll();
    document.querySelectorAll("[class*='webcast-chatroom___item']").forEach(n => S.push(n));
  }, 1000);
  return 'installed';
})();
"""

# 返回 JSON 字符串而不是对象：DrissionPage 4.1.1.4 在页面繁忙时拿不到返回值，
# 只给回 {'type':'object','objectId':...}，然后抛「js结果解析错误」。走字符串
# 这条路，只要脚本执行成功，内容一定拿得到。
JS_DRAIN = ("return window.__DYDM ? JSON.stringify(window.__DYDM.drain()) "
            ": JSON.stringify({items: [], dropped: 0});")

JS_HEALTH = r"""
return (() => {
  if (!window.__DYDM) return {ok: false, installed: false};
  const lists = document.querySelectorAll("[class*='webcast-chatroom___list']").length;
  const items = document.querySelectorAll("[class*='webcast-chatroom___item']").length;
  const body = (document.body.innerText || '');
  // 只认“可见且文字完全等于状态”的元素，避免页面里隐藏的推荐卡片/历史记录
  // 带着「直播已结束」把正常直播误判成下播。
  const ended = Array.prototype.some.call(
    document.querySelectorAll('div,span'),
    (el) => {
      if (!el.getClientRects().length) return false;
      const t = (el.innerText || '').trim();
      return t === '直播已结束' || t === '主播已离开';
    }
  );
  return {ok: lists > 0, installed: true, lists: lists, items: items,
          loading: body.indexOf('直播加载中') >= 0,
          ended: ended,
          title: document.title};
})();
"""

JS_REINSTALL = r"""
if (window.__DYDM && window.__DYDM_TIMER) { clearInterval(window.__DYDM_TIMER); }
window.__DYDM = null;
return 'cleared';
"""


# ---------------------------------------------------------------- 解析

RE_ENTER = re.compile(r"(来了|进入直播间|进入了直播间)$")
RE_LEAVE = re.compile(r"(离开了直播间|离开了|退出了直播间)$")
RE_FOLLOW = re.compile(r"(关注了主播|关注了直播间)")
RE_LIKE = re.compile(r"(点亮了|为主播点赞|赞了)")
RE_GIFT = re.compile(r"(送出了|送出|赠送给主播|投喂了)")
RE_ROOM_MSG = re.compile(r"(欢迎来到直播间|直播间公告|严禁未成年人)")


def classify(raw: str, room_msg: bool) -> str:
    if room_msg:
        return "system"
    if not raw:
        return "unknown"
    if RE_ROOM_MSG.search(raw):
        return "system"
    if RE_ENTER.search(raw):
        return "enter"
    if RE_LEAVE.search(raw):
        return "leave"
    if RE_FOLLOW.search(raw):
        return "follow"
    if RE_GIFT.search(raw):
        return "gift"
    if RE_LIKE.search(raw):
        return "like"
    return "chat"


def split_nickname(rec: dict) -> tuple[str, str]:
    """把一条弹幕拆成 (昵称, 正文)。

    抖音的条目结构是 <昵称 span><正文 span>，两块分别是叶子文本节点。
    昵称常带掩码（如「南*****」）。
    """
    leaves = rec.get("leaves") or []
    texts = [l["text"] for l in leaves if l.get("text", "").strip()]
    raw = rec.get("raw", "")
    if not texts:
        return "", raw

    if len(texts) >= 2:
        nick = texts[0].strip()
        body = "".join(texts[1:]).lstrip("：: ").strip()
        if nick and body:
            return nick, body

    m = re.match(r"^(\S+?)\s*[：:]\s*(.+)$", raw)
    if m:
        return m.group(1), m.group(2).strip()
    m = re.match(r"^(\S+)\s+(.+)$", raw)
    if m:
        return m.group(1), m.group(2).strip()
    return "", raw


def normalize_room(arg: str) -> tuple[str, str]:
    """返回 (url, room_id)。"""
    arg = (arg or "").strip()
    m = re.search(r"live\.douyin\.com/(\w+)", arg)
    if m:
        rid = m.group(1)
    elif arg.isdigit():
        rid = arg
    else:
        raise SystemExit(f"认不出直播间地址：{arg!r}（要形如 https://live.douyin.com/123456 或直接给数字）")
    return f"https://live.douyin.com/{rid}", rid


# ---------------------------------------------------------------- 监听器

class DanmakuListener:
    """常驻监听器。

    start() 起后台线程；stop() 收尾。也可以直接 run_forever() 阻塞跑。
    """

    def __init__(self, room: str = DEFAULT_ROOM,
                 drain_interval: float = DRAIN_INTERVAL,
                 headless: bool = False,
                 user_data: str | None = None,
                 on_message: Callable[[Danmaku], None] | None = None,
                 reconnect_max: int = 5,
                 verbose: bool = True):
        self.url, self.room_id = normalize_room(room)
        # 终端切换房间：只登记，页面导航由采集线程自己做
        self._pending_room: str | None = None
        self.drain_interval = max(0.05, drain_interval)
        self.headless = headless
        self.user_data = user_data
        self.reconnect_max = reconnect_max
        self.verbose = verbose

        self._callbacks: list[Callable[[Danmaku], None]] = []
        if on_message:
            self._callbacks.append(on_message)

        self._page: ChromiumPage | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

        # 去重：页面重载后 JS 里的 seen 会丢，Python 侧再兜一层
        self._seen_ids: deque[str] = deque(maxlen=20000)
        self._seen_set: set[str] = set()

        # 最近消息（给 HTTP 接口用）
        self.recent: deque[Danmaku] = deque(maxlen=3000)

        # 订阅者队列（SSE）
        self._subs: list[queue.Queue] = []

        # 统计
        self.total = 0
        self.dropped = 0
        self.reconnects = 0
        self.started_at = 0.0
        self.latencies: deque[int] = deque(maxlen=500)
        self.by_kind: dict[str, int] = {}

    # -------- 对外接口

    def on_message(self, fn: Callable[[Danmaku], None]) -> Callable:
        """注册回调，可叠加多个。"""
        self._callbacks.append(fn)
        return fn

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def start(self) -> "DanmakuListener":
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop_forever, daemon=True,
                                        name="danmaku-listener")
        self._thread.start()
        return self

    def stop(self, timeout: float = 8.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def run_forever(self) -> None:
        self._loop_forever()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def page(self):
        """给上层刮数据用（在线人数、点赞）。没起来的时候是 None。"""
        return self._page

    def iter_messages(self) -> Iterator[Danmaku]:
        """边跑边迭代（自己负责 stop）。"""
        q = self.subscribe()
        try:
            while True:
                try:
                    yield q.get(timeout=1.0)
                except queue.Empty:
                    if not self.running:
                        return
        finally:
            self.unsubscribe(q)

    # -------- 内部

    def _emit(self, msg: Danmaku) -> None:
        self.total += 1
        self.by_kind[msg.kind] = self.by_kind.get(msg.kind, 0) + 1
        if msg.latency_ms >= 0:
            self.latencies.append(msg.latency_ms)
        self.recent.append(msg)

        for fn in self._callbacks:
            try:
                fn(msg)
            except Exception as e:      # 回调自己的 bug 不该拖垮监听
                print(f"[warn] 回调异常: {e}", file=sys.stderr)

        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    def _dedupe(self, msg: Danmaku) -> bool:
        """True = 新消息。"""
        key = msg.msg_id or f"{msg.kind}:{msg.raw[:60]}"
        if key in self._seen_set:
            return False
        # 队列满了先把最老的挤出去，保证 set 和 deque 同步
        if len(self._seen_ids) == self._seen_ids.maxlen:
            evicted = self._seen_ids.popleft()
            self._seen_set.discard(evicted)
        self._seen_set.add(key)
        self._seen_ids.append(key)
        return True

    def _open_page(self) -> None:
        from danmaku_base import claim_profile

        user_data = claim_profile(self.user_data) if self.user_data else None
        co, name = make_browser_options(headless=self.headless, user_data=user_data)
        co.set_argument("--window-size=1500,950")
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        if self.verbose:
            # 端口打出来：「到底连的是哪个浏览器」是排查串场问题的第一现场
            print(f"[browser] {name} port={getattr(co, '_address', '?')} "
                  f"profile={user_data or '(默认)'}", file=sys.stderr)
        self._page = launch_page(co)
        self._page.get(self.url)
        time.sleep(1)
        # 有些房间要点一下播放区才拉流、才渲染弹幕
        try:
            v = self._page.ele("css:video", timeout=4)
            if v:
                v.click()
        except Exception:
            pass
        # 不能固定等 5 秒就注入：部分房间此时弹幕容器还没渲染，
        # 注入后页面再重渲染会把监听丢掉，表现为一直 0 条。
        self._wait_chatroom(timeout=20.0)
        self._assert_room()
        self._install()

    def _chatroom_count(self) -> int:
        if not self._page:
            return 0
        try:
            raw = self._page.run_js(
                "return JSON.stringify(document.querySelectorAll("
                "\"[class*='webcast-chatroom___list']\").length)"
            )
            return int(json.loads(raw)) if raw else 0
        except Exception:
            return 0

    def _wait_chatroom(self, timeout: float = 20.0) -> bool:
        """等弹幕容器真正出现再注入，避免注入到还在重渲染的页面。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._chatroom_count() > 0:
                print("[live] 弹幕容器已出现", file=sys.stderr)
                return True
            time.sleep(0.5)
        print("[warn] 等待弹幕容器超时，继续注入监听", file=sys.stderr)
        return False

    def _assert_room(self) -> None:
        """确认浏览器真的停在目标房间上。

        不加这一步的话，一旦浏览器被复用（调试端口撞车 / 配置目录撞车），
        上层会安静地读着别的标签页，看板「有数据但房间不对」，极难定位。
        """
        if not self._page or not self.room_id:
            return
        try:
            url = (self._page.url or "") + " " + (self._page.title or "")
        except Exception:
            return
        if self.room_id not in url:
            print(f"[warn] 浏览器不在目标房间：期望 {self.room_id}，"
                  f"实际 {url.strip()[:120]}", file=sys.stderr)

    def _install(self) -> None:
        if not self._page:
            return
        try:
            self._page.run_js(JS_REINSTALL)
        except Exception:
            pass
        try:
            self._page.run_js(JS_INSTALL)
        except Exception as e:
            print(f"[warn] 注入监听失败: {e}", file=sys.stderr)

    def _reconnect(self, reason: str) -> bool:
        self.reconnects += 1
        print(f"[warn] {reason}，第 {self.reconnects} 次重连…", file=sys.stderr)
        if self.reconnects > self.reconnect_max:
            print("[error] 重连次数超限，放弃。", file=sys.stderr)
            return False
        try:
            if self._page:
                if self._page.url and self._page.url.rstrip("/") == self.url.rstrip("/"):
                    # 页面还在，只是监听丢了，重新注入即可
                    self._install()
                    time.sleep(1)
                    return True
                self._page.get(self.url)
                time.sleep(5)
                self._install()
            else:
                self._open_page()
            return True
        except Exception as e:
            print(f"[warn] 重连失败: {e}", file=sys.stderr)
            time.sleep(3)
            return False

    def switch_room(self, room: str) -> str:
        """运行中切直播间。注意：切换会重载页面，老房间的统计不再累计。"""
        self._pending_room = (room or "").strip()
        return self._pending_room

    def _loop_forever(self) -> None:
        self.started_at = time.time()
        self._open_page()

        last_stats = time.time()
        last_count = 0
        idle_ticks = 0
        ended_ticks = 0
        try:
            while not self._stop.is_set():
                time.sleep(self.drain_interval)

                if self._pending_room:
                    pend, self._pending_room = self._pending_room, None
                    try:
                        self.url, self.room_id = normalize_room(pend)
                        print(f"[room] 切换到 {self.url}", file=sys.stderr, flush=True)
                        if not self._reconnect("切换房间"):
                            print("[room] 切换失败，保持原页面", file=sys.stderr)
                    except Exception as e:
                        print(f"[room] 切换失败：{type(e).__name__}: {e}",
                              file=sys.stderr, flush=True)
                    continue

                try:
                    raw = self._page.run_js(JS_DRAIN)
                    # JS_DRAIN 现在回的是 JSON 字符串（见上面注释）
                    if isinstance(raw, str):
                        res = json.loads(raw) if raw else {}
                    elif isinstance(raw, dict):
                        res = raw
                    else:
                        res = {}
                except (ContextLostError, PageDisconnectedError):
                    if not self._reconnect("页面跳转/断流"):
                        break
                    continue
                except Exception as e:
                    if not self._reconnect(f"取数异常({e})"):
                        break
                    continue

                items = res.get("items") or []
                self.dropped += int(res.get("dropped") or 0)

                now_ms = int(time.time() * 1000)
                for rec in items:
                    msg = self._build(rec, now_ms)
                    if msg is None or not self._dedupe(msg):
                        continue
                    self._emit(msg)

                # 容器不见了（比如掉登录、页面被改成登录页）：触发重连
                if not items:
                    idle_ticks += 1
                    if idle_ticks % 40 == 0:      # 约每 6 秒查一次
                        try:
                            h = self._page.run_js(JS_HEALTH) or {}
                        except Exception:
                            h = {}
                        if h.get("ended") and not h.get("loading"):
                            ended_ticks += 1
                            if ended_ticks >= 2:
                                print("[info] 直播已结束（连续确认）。", file=sys.stderr)
                                break
                        else:
                            ended_ticks = 0
                        if not h.get("ok"):
                            if not self._reconnect("弹幕容器消失"):
                                break
                else:
                    idle_ticks = 0
                    ended_ticks = 0

                # 周期统计
                if time.time() - last_stats >= STATS_INTERVAL:
                    self._print_stats(time.time() - last_stats,
                                      self.total - last_count)
                    last_stats = time.time()
                    last_count = self.total
        finally:
            self._shutdown()

    def _build(self, rec: dict, now_ms: int) -> Danmaku | None:
        raw = rec.get("raw") or ""
        room_msg = bool(rec.get("roomMsg"))
        if not raw and not room_msg:
            return None

        kind = classify(raw, room_msg)
        if kind in ("enter", "follow", "gift", "like"):
            nick, content = split_nickname(rec)
            if not content:
                content = raw
        elif kind == "system":
            nick, content = "", raw
        else:
            nick, content = split_nickname(rec)

        captured = rec.get("t")
        latency = (now_ms - int(captured)) if captured else -1

        return Danmaku(
            ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            epoch_ms=now_ms,
            room_id=self.room_id,
            msg_id=rec.get("id") or "",
            kind=kind,
            nickname=nick,
            content=content,
            raw=raw,
            latency_ms=max(0, latency) if latency >= 0 else 0,
        )

    def _print_stats(self, window: float, delta: int) -> None:
        if not self.verbose:
            return
        rate = delta / window if window > 0 else 0
        lat = ""
        if self.latencies:
            s = sorted(self.latencies)
            p50 = s[len(s) // 2]
            p95 = s[min(len(s) - 1, int(len(s) * 0.95))]
            lat = f" | 延迟 p50={p50}ms p95={p95}ms"
        drop = f" | 丢弃={self.dropped}" if self.dropped else ""
        print(f"--- 累计 {self.total} 条 | 近 {window:.0f}s {rate:.1f} 条/秒{lat}"
              f" | 重连={self.reconnects}{drop}", file=sys.stderr)

    def _shutdown(self) -> None:
        if self._page:
            try:
                self._page.quit()
            except Exception:
                pass
            self._page = None


# ---------------------------------------------------------------- HTTP 接口

def serve_http(listener: DanmakuListener, port: int) -> ThreadingHTTPServer:
    """起一个只读的本地 HTTP 服务：/danmaku /stream /health。"""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def handle_one_request(self):
            # 客户端半路断开时 socketserver 会刷一堆 traceback，这里吞掉
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/health":
                return self._json({
                    "ok": listener.running,
                    "room_id": listener.room_id,
                    "total": listener.total,
                    "by_kind": listener.by_kind,
                    "reconnects": listener.reconnects,
                    "uptime_s": int(time.time() - listener.started_at) if listener.started_at else 0,
                })

            if u.path == "/danmaku":
                qs = parse_qs(u.query)
                since = int(qs.get("since", ["0"])[0] or 0)
                kind = (qs.get("kind", [""])[0] or "").strip()
                rows = [m.to_dict() for m in listener.recent
                        if m.epoch_ms > since and (not kind or m.kind == kind)]
                return self._json({"count": len(rows), "items": rows})

            if u.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                q = listener.subscribe()
                try:
                    while True:
                        try:
                            msg = q.get(timeout=15)
                            data = json.dumps(msg.to_dict(), ensure_ascii=False)
                            self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")   # 心跳保活
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError, OSError):
                    # 浏览器刷新/关窗很正常，静默收尾就行
                    pass
                finally:
                    listener.unsubscribe(q)
                return

            self._json({"error": "not found"}, 404)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            # 断开连接的噪音不打印，其它异常照常吐
            import sys as _sys
            et = _sys.exc_info()[0]
            if et and issubclass(et, (ConnectionError, OSError)):
                return
            super().handle_error(request, client_address)

    srv = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="danmaku-http").start()
    return srv


# ---------------------------------------------------------------- 输出

class CsvSink:
    FIELDS = ["ts", "epoch_ms", "room_id", "msg_id", "kind",
              "nickname", "content", "raw", "latency_ms"]

    def __init__(self, path: str):
        self.fh = open(path, "a", newline="", encoding="utf-8-sig")
        self.w = csv.DictWriter(self.fh, fieldnames=self.FIELDS)
        if self.fh.tell() == 0:
            self.w.writeheader()

    def __call__(self, msg: Danmaku) -> None:
        self.w.writerow(msg.to_dict())
        self.fh.flush()

    def close(self) -> None:
        try:
            self.fh.close()
        except Exception:
            pass


class JsonlSink:
    def __init__(self, path: str):
        self.fh = open(path, "a", encoding="utf-8")

    def __call__(self, msg: Danmaku) -> None:
        self.fh.write(json.dumps(msg.to_dict(), ensure_ascii=False) + "\n")
        self.fh.flush()

    def close(self) -> None:
        try:
            self.fh.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 入口

def main() -> int:
    ap = argparse.ArgumentParser(
        description="抖音直播间弹幕实时监听（DOM 方案，不逆向）")
    ap.add_argument("room", nargs="?", default=None,
                    help="直播间链接或房间号；不填就用文件顶部的 DEFAULT_ROOM")
    ap.add_argument("--duration", type=float, default=DEFAULT_DURATION,
                    help=f"跑多久（秒）；0 = 一直跑。默认 {DEFAULT_DURATION}")
    ap.add_argument("--out", default=DEFAULT_OUT, help=f"CSV 输出路径，默认 {DEFAULT_OUT}")
    ap.add_argument("--jsonl", default=None, help="同时写一份 JSONL（流式消费用）")
    ap.add_argument("--http", type=int, default=None, help="起本地 HTTP 服务，指定端口")
    ap.add_argument("--interval", type=float, default=DRAIN_INTERVAL,
                    help=f"取数间隔（秒），默认 {DRAIN_INTERVAL}")
    ap.add_argument("--headless", action="store_true", help="无头模式（部分房间不出弹幕）")
    ap.add_argument("--user-data", default=None, help="Chrome 用户目录（保留登录态）")
    ap.add_argument("--quiet", action="store_true", help="不打印每条弹幕")
    args = ap.parse_args()

    url, room_id = normalize_room(args.room or DEFAULT_ROOM)
    print(f"目标直播间 {room_id}  {url}", file=sys.stderr)

    mon = DanmakuListener(room=url, drain_interval=args.interval,
                          headless=args.headless, user_data=args.user_data)

    csv_sink = CsvSink(args.out) if args.out else None
    jsonl_sink = JsonlSink(args.jsonl) if args.jsonl else None

    @mon.on_message
    def _print(msg: Danmaku) -> None:
        if not args.quiet:
            print(msg)
        if csv_sink:
            csv_sink(msg)
        if jsonl_sink:
            jsonl_sink(msg)

    if args.http:
        serve_http(mon, args.http)
        print(f"HTTP 接口已开：http://127.0.0.1:{args.http}/health", file=sys.stderr)

    mon.start()
    t0 = time.time()
    try:
        while mon.running:
            time.sleep(0.5)
            if args.duration and time.time() - t0 >= args.duration:
                break
    except KeyboardInterrupt:
        print("\n[info] 收到 Ctrl+C，收尾…", file=sys.stderr)
    finally:
        mon.stop()
        for s in (csv_sink, jsonl_sink):
            if s:
                s.close()

    print(f"\n共监听 {mon.total} 条 | 重连 {mon.reconnects} 次 | "
          f"丢弃 {mon.dropped} | 分类 {mon.by_kind}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
