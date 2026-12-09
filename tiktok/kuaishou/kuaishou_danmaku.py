"""快手网页直播间弹幕实时监听器。

跟抖音版（douyin_danmaku.py）思路一样：不逆向、不抓 WebSocket，用 DrissionPage 打开
真实 Chrome，注入 MutationObserver 盯 DOM 新增节点。

快手跟抖音的两处关键差异（这是本文件存在的理由）：
1. **没有 data-id** —— 条目没有唯一标识，去重只能靠「DOM 元素身份」（WeakMap）。
   好快手的聊天区是追加式、旧节点滚出就删，所以元素身份是可靠的。
2. **表情是 <img alt="[捂脸]">** —— 直接取 innerText 会把表情吃掉，得遍历叶子节点把
   img 的 alt 拼回来，否则「[捂脸]」这种纯表情弹幕会变成空串。
"""
from __future__ import annotations

import argparse
import random
import sys
import threading
import time
from datetime import datetime
from queue import Empty, Queue
from typing import Callable

from danmaku_base import (CsvSink, Danmaku, JsonlSink, Stats,
                          detect_platform, launch_page,
                          make_browser_options, serve_http)

# ---------------------------------------------------------------- 配置

DEFAULT_ROOM = "https://live.kuaishou.com/u/RU21999999"
DEFAULT_DURATION = 0          # 0 = 一直跑
DEFAULT_OUT = "danmaku_ks.csv"
DRAIN_INTERVAL = 0.15
STATS_INTERVAL = 10.0

# 选择器集中在两行，快手改版只改这里
SEL_LIST = ".chat-history"     # 弹幕滚动容器
SEL_ITEM = ".comment-cell"     # 单条

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------- 注入的 JS

# 注意：DrissionPage 的 run_js 会把整段代码当函数体执行，只有在顶层写 return
# 才能把值带回来。所以下面每个常量都以 `return (() => {...})()` 开头——早期写成
# 裸 IIFE，返回值被丢掉，注入永远「返回 None」。这句话别删。
JS_INSTALL = r"""
const __A = arguments;
return (() => {
  if (window.__KS && window.__KS.installed) return 'already';
  const SEL_LIST = __A[0] || '.chat-history';
  const SEL_ITEM = __A[1] || '.comment-cell';

  const S = window.__KS = {
    installed: true,
    seq: 0,
    buf: [],
    dropped: 0,
    bufMax: 4000,
    seen: new WeakMap(),   // element -> {id, key}
    timer: null,
    lists: 0,
    scans: 0,
    lastScan: 0,
    baselineDone: false,
  };

  // 把节点里的文字榨出来：文本节点直接取，img 取 alt（快手表情就是 img）
  function textOf(node) {
    const parts = [];
    const walk = (n) => {
      if (n.nodeType === 3) {
        const t = n.nodeValue;
        if (t) parts.push(t);
        return;
      }
      if (n.nodeType !== 1) return;
      const tag = n.tagName;
      if (tag === 'IMG') { parts.push(n.alt || ''); return; }
      if (tag === 'SCRIPT' || tag === 'STYLE') return;
      for (const c of n.childNodes) walk(c);
    };
    walk(node);
    return parts.join('').replace(/\s+/g, ' ').trim();
  }

  function nickOf(el) {
    const u = el.querySelector('.username');
    if (!u) return '';
    let t = textOf(u);
    t = t.replace(/[：:]\s*$/, '').trim();
    return t;
  }

  function bodyOf(el) {
    // .comment 是正文容器；快手正文可能有多层嵌套，取第一个能榨出字的
    const cands = el.querySelectorAll('.comment');
    for (const c of cands) {
      const t = textOf(c);
      if (t) return t;
    }
    return '';
  }

  function kindOf(el, nick, body, raw) {
    const cls = (typeof el.className === 'string' ? el.className : '') || '';
    if (/fold/.test(cls)) return 'enter';
    if (/gift/.test(cls)) return 'gift';
    if (/enter|join/i.test(cls)) return 'enter';
    if (!body) {
      // 有些进场提示只有文字没有正文
      if (/来了|进入直播间|加入了/.test(nick)) return 'enter';
      return 'unknown';
    }
    if (/^来了$|来了$|进入直播间|加入了直播间/.test(body)) return 'enter';

    // 快手把限流、公告这类提示也塞进聊天区，昵称固定是「系统消息」。
    // 不单独归类的话，Agent 会把它当观众发言去回复，CSV 里也混进脏数据。
    if (nick === '系统消息' || /请求过快/.test(raw || body)) return 'system';

    // 点赞：「月亮 ゜ 点亮了」这类，快手不放进聊天语义里，单独归类。
    // 不修的话它会当成 chat 进分类器，白占一次需应答名额。
    if (/^(点亮了|点亮|赞了|点了个赞)$/.test(body)) return 'like';
    if (/点亮了|点亮了直播间/.test(raw || body)) return 'like';

    // 送礼：正文常常只剩「送」或「送 ×13」，礼物名在图片里（快照里是空 alt），
    // 至少别把它当聊天，否则 Agent 会尝试回一句「送」。
    if (/^送/.test(body) || /送\s*[×xX]\s*\d+/.test(raw || '')) return 'gift';

    return 'chat';
  }

  function emit(el, force) {
    const nick = nickOf(el);
    const body = bodyOf(el);
    const raw = textOf(el);
    if (!nick && !body && !raw) return;
    const key = nick + '\u0001' + body;
    const rec = S.seen.get(el);
    if (rec) {
      if (rec.key === key) return;         // 同一元素同一内容，已经发过
      // 元素被复用了（虚拟滚动），内容变了 → 当作新的一条
    }
    S.seen.set(el, { key: key });
    if (!force) {
      const kind = kindOf(el, nick, body, raw);
      S.seq += 1;
      const now = Date.now();
      S.buf.push({
        id: 'ks' + S.seq,
        kind: kind,
        nickname: nick,
        content: body,
        raw: raw,
        t: now,
      });
      if (S.buf.length > S.bufMax) {
        const drop = S.buf.splice(0, S.buf.length - 2000);
        S.dropped += drop.length;
      }
    }
  }

  function scan(force) {
    const boxes = document.querySelectorAll(SEL_LIST);
    S.lists = boxes.length;
    S.scans += 1;
    S.lastScan = Date.now();
    for (const box of boxes) {
      const items = box.querySelectorAll(SEL_ITEM);
      for (const el of items) emit(el, force);
    }
  }

  // 首次扫一遍：只登记不发送。否则一启动就把历史弹幕（可能是 20 条前）全灌进管道。
  scan(true);

  // 观察新节点
  function attach() {
    const boxes = document.querySelectorAll(SEL_LIST);
    if (!boxes.length) return 0;
    for (const box of boxes) {
      if (box.__ksObs) continue;
      box.__ksObs = true;
      const ob = new MutationObserver(() => { scan(false); });
      ob.observe(box, { childList: true, subtree: true, characterData: true });
    }
    return boxes.length;
  }
  attach();

  // 兜底轮询：MutationObserver 有时会漏（比如整个容器被替换），1 秒扫一次
  if (S.timer) clearInterval(S.timer);
  S.timer = setInterval(() => { attach(); scan(false); }, 1000);

  return 'ok';
})()
"""

JS_DRAIN = r"""
return (() => {
  const S = window.__KS;
  if (!S) return { items: [], dropped: 0, ok: false };
  const items = S.buf.splice(0, S.buf.length);
  return { items: items, dropped: S.dropped, ok: true };
})()
"""

JS_HEALTH = r"""
const __A = arguments;
return (() => {
  const S = window.__KS;
  const SEL_LIST = __A[0] || '.chat-history';
  const SEL_ITEM = __A[1] || '.comment-cell';
  const box = document.querySelector(SEL_LIST);
  return {
    ok: !!S && S.installed,
    lists: document.querySelectorAll(SEL_LIST).length,
    items: box ? box.querySelectorAll(SEL_ITEM).length : 0,
    loading: !!S && (Date.now() - (S.lastScan || 0) < 3000),
    scans: S ? S.scans : 0,
    title: document.title || '',
  };
})()
"""

# 房间到底在不在播。0 条弹幕有很多种原因（没人说话 / 已下播 / 被限流 /
# 采集器坏了），不区分就只能盯着 0 发呆，所以单独探一次。
JS_ROOM = r"""
return (() => {
  const v = document.querySelector('video');
  const body = (document.body.innerText || '').slice(0, 6000);
  const ended = /直播已结束|主播已离开|暂未开播|页面不存在|直播间不存在/.test(body);
  const throttle = /请求过快/.test(body);
  return {
    ended: ended,
    throttle: throttle,
    hasVideo: !!v,
    ready: v ? v.readyState : -1,
    title: document.title || '',
    lists: document.querySelectorAll('.chat-history').length,
  };
})()
"""

JS_REINSTALL = r"""
return (() => {
  if (window.__KS && window.__KS.timer) clearInterval(window.__KS.timer);
  window.__KS = null;
  document.querySelectorAll('.chat-history').forEach(b => { b.__ksObs = false; });
  return 'cleared';
})()
"""


def _now() -> tuple[str, int]:
    t = time.time()
    return datetime.fromtimestamp(t).strftime("%H:%M:%S"), int(t * 1000)


class KuaishouListener:
    """快手直播间弹幕监听器。接口跟抖音版对齐，上层不用区分平台。"""

    def __init__(
        self,
        room: str = DEFAULT_ROOM,
        drain_interval: float = DRAIN_INTERVAL,
        headless: bool = False,
        user_data: str | None = None,
        on_message: Callable[[Danmaku], None] | None = None,
        reconnect_max: int = 5,
        verbose: bool = True,
        need_login: bool = False,
    ):
        self.room = self._normalize_room(room)
        self.drain_interval = drain_interval
        self.headless = headless
        self.user_data = user_data
        self.reconnect_max = reconnect_max
        self.verbose = verbose
        self.need_login = need_login

        self.stats = Stats()
        self._callbacks: list[Callable[[Danmaku], None]] = []
        self._subs: list[Queue] = []
        self._subs_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._page = None
        self._driver = None
        self._cmd_q: Queue = Queue()
        self._reconnects = 0
        self._seen_ids: set[str] = set()
        self._seen_order: list[str] = []
        # 房间状态：ok / ended（下播）/ throttled（被限流）/ stalled（视频卡住）
        # 光看「0 条」分不清是哪种情况，上层/to 终端要能显示这个。
        self.state: str = "ok"
        if on_message:
            self._callbacks.append(on_message)

    # ---------------------------------------------------------- 工具

    @staticmethod
    def _normalize_room(room: str) -> str:
        room = (room or "").strip()
        if not room:
            return DEFAULT_ROOM
        if room.startswith("http"):
            # 快手选择器在抖音页面上永远匹配不到，早点报错比跑一整晚 0 条强
            if detect_platform(room) == "douyin":
                raise ValueError(
                    f"这是抖音直播间地址，快手采集器打不开：{room}\n"
                    f'请用 python danmaku_live.py "{room}" '
                    f'或 python -m agent.main "{room}"（会自动识别平台）')
            return room
        if room.isdigit():
            # 快手网页直播间的房间号不能直接拼，只能用 /u/<用户id>。
            # 数字房间号先当用户 id 试，失败会重连，日志里会说清。
            return f"https://live.kuaishou.com/u/{room}"
        return f"https://live.kuaishou.com/u/{room.lstrip('@')}"

    def _log(self, *a) -> None:
        if self.verbose:
            print(*a, file=sys.stderr, flush=True)

    # ---------------------------------------------------------- 订阅

    def on_message(self, fn: Callable[[Danmaku], None]) -> None:
        self._callbacks.append(fn)

    def subscribe(self) -> Queue:
        q: Queue = Queue(maxsize=1000)
        with self._subs_lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: Queue) -> None:
        with self._subs_lock:
            if q in self._subs:
                self._subs.remove(q)

    def _dispatch(self, d: Danmaku) -> None:
        for fn in list(self._callbacks):
            try:
                fn(d)
            except Exception as e:
                self._log(f"[warn] callback error: {type(e).__name__}: {e}")
        with self._subs_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(d)
            except Exception:
                pass

    # ---------------------------------------------------------- 生命周期

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def page(self):
        """给上层刮在线人数之类用。"""
        return self._page

    def start(self) -> "KuaishouListener":
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ks-danmaku")
        self._thread.start()
        return self

    def stop(self, timeout: float = 8.0) -> None:
        self._stop.set()
        try:
            self._cmd_q.put_nowait("stop")
        except Exception:
            pass
        if self._thread:
            self._thread.join(timeout=timeout)
        try:
            if self._page:
                self._page.quit()
        except Exception:
            pass
        self._thread = None

    def run_forever(self) -> None:
        self.start()
        while self.running:
            time.sleep(0.5)

    def iter_messages(self):
        q = self.subscribe()
        try:
            while self.running:
                try:
                    yield q.get(timeout=1.0)
                except Empty:
                    continue
        finally:
            self.unsubscribe(q)

    # ---------------------------------------------------------- 内部

    def _open(self):
        from danmaku_base import claim_profile

        user_data = claim_profile(self.user_data) if self.user_data else None
        co, name = make_browser_options(
            headless=self.headless, user_data=user_data, user_agent=USER_AGENT,
        )
        self._log(f"[browser] {name} port={getattr(co, '_address', '?')} "
                  f"profile={user_data or '(默认)'}")
        self._driver = co
        self._page = launch_page(co)
        self._page.get(self.room)
        time.sleep(4)
        # 点一下视频区域，很多直播间要交互才拉流
        try:
            v = self._page.ele("css:video", timeout=3)
            if v:
                v.click()
        except Exception:
            pass
        time.sleep(2)
        self._assert_room()

    def _assert_room(self) -> None:
        """确认浏览器真的停在目标房间（浏览器被复用时上层会静默读别人的标签页）。"""
        if not self._page:
            return
        rid = (self.room or "").rstrip("/").rsplit("/", 1)[-1]
        if not rid:
            return
        try:
            url = (self._page.url or "") + " " + (self._page.title or "")
        except Exception:
            return
        if rid not in url:
            self._log(f"[warn] 浏览器不在目标房间：期望 {rid}，实际 {url.strip()[:120]}")

    def _inject(self) -> bool:
        try:
            r = self._page.run_js(JS_INSTALL, SEL_LIST, SEL_ITEM)
            ok = r in ("ok", "already")
            if not ok:
                self._log(f"[warn] inject returned {r}")
            return ok
        except Exception as e:
            self._log(f"[warn] inject failed: {type(e).__name__}: {e}")
            return False

    def _reconnect(self) -> bool:
        self._reconnects += 1
        self.stats.reconnects = self._reconnects
        if self._reconnects > self.reconnect_max:
            self._log(f"[fatal] 重连 {self._reconnects} 次仍失败，放弃")
            return False
        self._log(f"[reconnect] 第 {self._reconnects} 次")
        time.sleep(min(3 * self._reconnects, 15))
        try:
            if self._page:
                try:
                    self._page.run_js(JS_REINSTALL)
                except Exception:
                    pass
                # 页面还在就先只重新注入
                try:
                    title = self._page.title
                    if title:
                        if self._inject():
                            return True
                except Exception:
                    pass
                try:
                    self._page.get(self.room)
                    time.sleep(5)
                    if self._inject():
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        # 页面彻底没了，重开
        try:
            self._open()
            return self._inject()
        except Exception as e:
            self._log(f"[reconnect] reopen failed: {type(e).__name__}: {e}")
            return False

    def _drain_once(self) -> int:
        try:
            d = self._page.run_js(JS_DRAIN)
        except Exception as e:
            name = type(e).__name__
            if "ContextLost" in name or "Disconnect" in name or "TargetClosed" in name:
                raise
            self._log(f"[warn] drain: {name}: {e}")
            return 0
        if not d or not d.get("ok"):
            return 0
        if d.get("dropped"):
            self.stats.dropped = d["dropped"]
        items = d.get("items") or []
        n = 0
        for it in items:
            mid = str(it.get("id") or "")
            if mid:
                if mid in self._seen_ids:
                    continue
                self._seen_ids.add(mid)
                self._seen_order.append(mid)
                if len(self._seen_order) > 20000:
                    old = self._seen_order.pop(0)
                    self._seen_ids.discard(old)
            ts, epoch = _now()
            lat = 0
            t_dom = it.get("t")
            if isinstance(t_dom, (int, float)) and t_dom > 0:
                lat = max(0, int(epoch - t_dom))
            msg = Danmaku(
                ts=ts,
                epoch_ms=epoch,
                room_id=self.room.rsplit("/", 1)[-1],
                msg_id=mid,
                kind=it.get("kind") or "unknown",
                nickname=it.get("nickname") or "",
                content=it.get("content") or "",
                raw=it.get("raw") or "",
                latency_ms=lat,
                platform="kuaishou",
            )
            self.stats.add(msg)
            self._dispatch(msg)
            n += 1
        return n

    def _run(self) -> None:
        try:
            self._open()
        except Exception as e:
            self._log(f"[fatal] 打开直播间失败: {type(e).__name__}: {e}")
            return
        if not self._inject():
            if not self._reconnect():
                return
        self._log(f"[ok] 监听 {self.room}")

        idle = 0
        last_stats = time.time()
        while not self._stop.is_set():
            try:
                try:
                    cmd = self._cmd_q.get_nowait()
                    if cmd == "stop":
                        break
                except Empty:
                    pass

                n = self._drain_once()
                if n:
                    idle = 0
                else:
                    idle += 1

                # 空闲太久查一次健康
                if idle and idle % 40 == 0:
                    try:
                        h = self._page.run_js(JS_HEALTH, SEL_LIST, SEL_ITEM)
                    except Exception:
                        h = None
                    if h and not h.get("ok"):
                        self._log("[warn] JS 状态丢了，重注入")
                        if not self._reconnect():
                            break
                    elif h and h.get("items") == 0 and h.get("lists") == 0:
                        self._log("[warn] 弹幕容器消失，重连")
                        if not self._reconnect():
                            break

                # 更长时间一条都没有：探一下房间本身，别让 0 条静悄悄地待着。
                # 三种情况要分开报：下播了（该换房间）、被限流（该降速/换房）、
                # 页面还在只是真没人说话（正常冷场）。
                if idle and idle % 200 == 0:   # 约 30 秒（drain_interval=0.15）
                    try:
                        r = self._page.run_js(JS_ROOM) or {}
                    except Exception:
                        r = {}
                    if r.get("ended"):
                        self.state = "ended"
                        self._log("[room] 直播间已结束，停止监听")
                        self.stats.event = "ended"
                        break
                    if r.get("throttle"):
                        self.state = "throttled"
                        self._log("[room] 被限流（弹幕区出现「请求过快」），建议换房间或降低访问频率")
                        self.stats.event = "throttled"
                    elif r.get("hasVideo") and r.get("ready", 0) <= 0:
                        self.state = "stalled"
                        self._log("[room] 视频没在播（readyState=0），可能卡住了")
                        self.stats.event = "stalled"
                    elif self.state != "ok":
                        self.state = "ok"
                        self.stats.event = "ok"

                if time.time() - last_stats >= STATS_INTERVAL:
                    last_stats = time.time()
                    snap = self.stats.snapshot()
                    self._log(
                        f"[stats] total={snap['total']} {snap['by_kind']} "
                        f"p50={snap['lat_p50']}ms p95={snap['lat_p95']}ms"
                    )
                time.sleep(self.drain_interval)
            except KeyboardInterrupt:
                break
            except Exception as e:
                name = type(e).__name__
                if "ContextLost" in name or "Disconnect" in name or "TargetClosed" in name \
                        or "PageDisconnected" in name:
                    if not self._reconnect():
                        break
                else:
                    self._log(f"[warn] loop: {name}: {e}")
                    time.sleep(1)
        self._log("[stop]")


# ---------------------------------------------------------------- CLI

def demo_feed(listener: KuaishouListener) -> None:
    """不连浏览器的假弹幕，用于调试上层。"""
    lines = [
        ("小饼干", "主播这个多少钱"),
        ("云边喜乐", "主播牛哇"),
        ("路过的人", "200"),
        ("张宇阳", "有没有优惠"),
        ("阴雨天", "上链接了吗"),
    ]
    for i in range(200):
        if listener._stop.is_set():
            break
        nick, body = lines[i % len(lines)]
        ts, epoch = _now()
        d = Danmaku(ts=ts, epoch_ms=epoch, room_id="demo", msg_id=f"d{i}",
                    kind="chat", nickname=nick, content=body, raw=f"{nick}：{body}",
                    latency_ms=random.randint(20, 200), platform="kuaishou")
        listener.stats.add(d)
        listener._dispatch(d)
        time.sleep(0.4)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="快手直播间弹幕实时监听")
    ap.add_argument("room", nargs="?", default=DEFAULT_ROOM,
                    help="直播间 URL 或主播 id，默认用脚本里的 DEFAULT_ROOM")
    ap.add_argument("--duration", type=float, default=DEFAULT_DURATION, help="跑多少秒，0=一直跑")
    ap.add_argument("--out", default=DEFAULT_OUT, help="CSV 输出路径")
    ap.add_argument("--jsonl", default=None, help="同时写一份 JSONL")
    ap.add_argument("--http", type=int, default=0, help="起 HTTP 接口的端口，0=不开")
    ap.add_argument("--interval", type=float, default=DRAIN_INTERVAL, help="取数据间隔秒")
    ap.add_argument("--headless", action="store_true", help="无头模式")
    ap.add_argument("--user-data", default=None, help="Chrome 用户目录")
    ap.add_argument("--quiet", action="store_true", help="不逐条打印")
    ap.add_argument("--demo", action="store_true", help="假弹幕演示，不启动浏览器")
    args = ap.parse_args(argv)

    listener = KuaishouListener(
        room=args.room,
        drain_interval=args.interval,
        headless=args.headless,
        user_data=args.user_data,
        verbose=not args.quiet,
    )

    sink = CsvSink(args.out)
    jsonl = JsonlSink(args.jsonl) if args.jsonl else None
    if not args.demo:
        listener.on_message(sink.write)
        if jsonl:
            listener.on_message(jsonl.write)
        if not args.quiet:
            listener.on_message(lambda d: print(d, flush=True))

    if args.http:
        serve_http(listener.stats, listener, args.http)
        print(f"[http] http://127.0.0.1:{args.http}/health", file=sys.stderr, flush=True)

    try:
        if args.demo:
            demo_feed(listener)
        else:
            # start() 起后台线程，主线程在这儿等时长。
            # 早期写成 run_forever() 再等 duration——它阻塞到进程结束，duration 永远轮不到。
            listener.start()
            t0 = time.time()
            while not listener._stop.is_set():
                if args.duration > 0 and time.time() - t0 >= args.duration:
                    break
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if not args.demo:
            listener.stop()
        sink.close()
        if jsonl:
            jsonl.close()
        snap = listener.stats.snapshot()
        print(f"[done] total={snap['total']} {snap['by_kind']} -> {args.out}",
              file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
