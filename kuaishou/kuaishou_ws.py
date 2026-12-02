"""快手网页直播间弹幕：WebSocket 旁路版。

跟 `kuaishou_danmaku.py`（DOM 版）的区别：
- DOM 版每 DRAIN_INTERVAL 扫一遍 DOM 再去重，延迟 80ms 上下，且拿不到点赞数；
- 本文件在页面里劫持 `window.WebSocket`，页面自己完成握手 / token / 心跳，
  我们只复制二进制帧，按 protobuf 解出来。延迟从「轮询间隔」降到毫秒级。

为什么不是纯协议实现：裸连 wss 需要 websocketToken、liveStreamId 和 __NS_sig3
签名，签名一改就废；借页面的连接则天然免疫这套风控。

协议定义（SocketMessage / SCWebFeedPush / WebCommentFeed 等）来自
github.com/qqxx6661/live-comment-control-stream 的 kuaishou.proto。
字段号是线上的事实标准，改版时先跑 `--dump-frames` 存原始帧再对照。

**前提**：页面自己得能拿到 websocketinfo 的下发（result=1）。若被风控
（result=2 / 弹幕区「请求过快」），本文件会一直收到 0 帧，日志会明确报
`no-ws`，此时用 DOM 版或换出口 IP，别无解。
"""
from __future__ import annotations

import argparse
import base64
import sys
import threading
import time
import zlib
from datetime import datetime
from queue import Empty, Queue
from typing import Callable

from danmaku_base import (CsvSink, Danmaku, JsonlSink, Stats, launch_page,
                          make_browser_options, serve_http)

# ---------------------------------------------------------------- 配置

DEFAULT_ROOM = "https://live.kuaishou.com/u/3xz96kaifhw8ec4"
DEFAULT_OUT = "danmaku_ks_ws.csv"
DRAIN_INTERVAL = 0.08
STATS_INTERVAL = 10.0
NO_WS_WARN_AFTER = 25.0      # 这么久没有任何 WS 连接就报一次 no-ws
WAIT_LIVE_SEC = 60.0         # 这么久收不到任何帧就重载页面（未开播 / 断流）
BUFFER_MAX = 600             # 页面侧环形缓冲，防止下游卡住时无限涨

# PayloadType 里我们用得到的几个
PT_ENTER_ROOM_ACK = 300
PT_FEED_PUSH = 310
PT_ERROR = 103

# 单帧解出来的弹幕条数上限。一帧正常只有几条，超过就是解错了。
FEED_ITEMS_MAX = 200

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------- 注入的 JS

# 只做三件事：记录地址、把 ArrayBuffer 转 base64、带上到达时间。
# 不做解析——解析放 Python 里，改协议不用动注入代码。
JS_HOOK = r"""
(() => {
  if (window.__KSWS) return 'already';
  const Native = window.WebSocket;
  const S = window.__KSWS = {
    urls: [],
    counts: {bin: 0, txt: 0, drop: 0},
    frames: [],
    bufMax: __BUF_MAX__,
  };

  function b64(u8) {
    let s = '';
    const CH = 0x8000;   // 分块，直接 apply 整个数组会爆栈
    for (let i = 0; i < u8.length; i += CH) {
      s += String.fromCharCode.apply(null, u8.subarray(i, i + CH));
    }
    return btoa(s);
  }

  function W(url, protocols) {
    const ws = protocols === undefined ? new Native(url) : new Native(url, protocols);
    S.urls.push(String(url));
    ws.addEventListener('message', (ev) => {
      const d = ev.data;
      if (typeof d === 'string') { S.counts.txt += 1; return; }
      S.counts.bin += 1;
      try {
        const u8 = new Uint8Array(d);
        S.frames.push({t: Date.now(), n: u8.length, b64: b64(u8)});
        if (S.frames.length > S.bufMax) {
          S.counts.drop += S.frames.length - S.bufMax;
          S.frames.splice(0, S.frames.length - S.bufMax);
        }
      } catch (e) {
        S.counts.drop += 1;
      }
    });
    return ws;
  }

  W.prototype = Native.prototype;
  ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach((k, i) => {
    Object.defineProperty(W, k, {value: i});
  });
  window.WebSocket = W;
  window.__KSWS_READY = true;
  return 'ok';
})()
"""

JS_DRAIN = r"""
return (() => {
  const S = window.__KSWS;
  if (!S) return null;
  const frames = S.frames.splice(0, S.frames.length);
  return {frames: frames, counts: S.counts, urls: S.urls};
})()
"""

JS_HEALTH = r"""
return (() => {
  const S = window.__KSWS;
  return {
    ready: !!(S),
    urls: S ? S.urls.slice(0, 4) : [],
    counts: S ? S.counts : {},
    queued: S ? S.frames.length : 0,
    title: document.title || '',
    throttle: /请求过快/.test((document.body && document.body.innerText || '').slice(0, 4000)),
  };
})()
"""

# ---------------------------------------------------------------- protobuf

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    out = 0
    shift = 0
    while True:
        if i >= len(buf):
            raise ValueError("varint 越界")
        b = buf[i]
        i += 1
        out |= (b & 0x7F) << shift
        if not b & 0x80:
            return out, i
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长")


def parse_fields(buf: bytes) -> list[tuple[int, int, object]]:
    """拆成 [(field_no, wire_type, value)]。只支持 0/1/2/5，其余直接判废。"""
    out: list[tuple[int, int, object]] = []
    i = 0
    n = len(buf)
    while i < n:
        key, i = _varint(buf, i)
        no, wire = key >> 3, key & 7
        if no == 0:
            raise ValueError("field 0")
        if wire == 0:
            v, i = _varint(buf, i)
            out.append((no, wire, v))
        elif wire == 1:
            if i + 8 > n:
                raise ValueError("fixed64 越界")
            out.append((no, wire, buf[i:i + 8]))
            i += 8
        elif wire == 2:
            ln, i = _varint(buf, i)
            if i + ln > n:
                raise ValueError("len 越界")
            out.append((no, wire, buf[i:i + ln]))
            i += ln
        elif wire == 5:
            if i + 4 > n:
                raise ValueError("fixed32 越界")
            out.append((no, wire, buf[i:i + 4]))
            i += 4
        else:
            raise ValueError(f"wire {wire}")
    return out


def _as_int(fields, no: int) -> int:
    for f, w, v in fields:
        if f == no and w == 0:
            return int(v)
    return 0


def _as_bytes(fields, no: int) -> bytes:
    for f, w, v in fields:
        if f == no and w == 2:
            return v  # type: ignore[return-value]
    return b""


def _as_str(fields, no: int) -> str:
    return _as_bytes(fields, no).decode("utf-8", "replace")


def _as_all(fields, no: int) -> list[bytes]:
    return [v for f, w, v in fields if f == no and w == 2]  # type: ignore[misc]


def _inflate(payload: bytes) -> bytes:
    """compressionType=2 是 gzip。解不开就原样返回，交给上层判废。"""
    try:
        return zlib.decompress(payload, 16 + zlib.MAX_WBITS)
    except zlib.error:
        return payload


def _now() -> tuple[str, int]:
    t = time.time()
    return datetime.fromtimestamp(t).strftime("%H:%M:%S"), int(t * 1000)


class KuaishouWSListener:
    """接口与 KuaishouListener 对齐，上层可以直接换。"""

    def __init__(
        self,
        room: str = DEFAULT_ROOM,
        drain_interval: float = DRAIN_INTERVAL,
        headless: bool = False,
        user_data: str | None = None,
        on_message: Callable[[Danmaku], None] | None = None,
        verbose: bool = True,
        dump_dir: str | None = None,
        reload_after: float = WAIT_LIVE_SEC,
    ):
        # 房间号规范化跟 DOM 版完全一样，直接复用，避免两处各写一份还写岔
        from kuaishou.kuaishou_danmaku import KuaishouListener

        self.room = KuaishouListener._normalize_room(room)
        self.room_id = self.room.rstrip("/").rsplit("/", 1)[-1]
        # 终端里输入新房间时只置标记，由采集线程自己导航，避免跨线程操作页面
        self._pending_room: str | None = None
        self.drain_interval = drain_interval
        self.headless = headless
        self.user_data = user_data
        self.verbose = verbose
        self.dump_dir = dump_dir
        # 0 表示不自动重载；开播前就启动时，靠它等到真正开播
        self.reload_after = reload_after

        self.stats = Stats()
        self.state = "starting"
        self.watching = ""
        self.likes = ""
        self.bad_frames = 0

        self._callbacks: list[Callable[[Danmaku], None]] = []
        self._subs: list[Queue] = []
        self._subs_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._page = None
        self._seq = 0
        self._last_frame_ts = 0.0
        self._seen: set[str] = set()
        self._seen_order: list[str] = []
        if on_message:
            self._callbacks.append(on_message)

    # ---------------------------------------------------------- 工具

    def _log(self, *a) -> None:
        if self.verbose:
            print(*a, file=sys.stderr, flush=True)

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

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def page(self):
        return self._page

    # ---------------------------------------------------------- 生命周期

    def start(self) -> "KuaishouWSListener":
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ks-ws")
        self._thread.start()
        return self

    def stop(self, timeout: float = 8.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        try:
            if self._page:
                self._page.quit()
        except Exception:
            pass
        self._thread = None

    # ---------------------------------------------------------- 打开页面

    def _open(self) -> None:
        from danmaku_base import claim_profile

        user_data = claim_profile(self.user_data) if self.user_data else None
        co, name = make_browser_options(
            headless=self.headless, user_data=user_data, user_agent=USER_AGENT,
        )
        self._log(f"[browser] {name} port={getattr(co, '_address', '?')} "
                  f"profile={user_data or '(默认)'}")
        self._page = launch_page(co)
        # 必须在 get 之前注入：页面脚本一执行，WebSocket 就已经建好了
        hook = JS_HOOK.replace("__BUF_MAX__", str(BUFFER_MAX))
        self._page.add_init_js(hook)
        self._page.get(self.room)
        time.sleep(4)
        try:
            v = self._page.ele("css:video", timeout=3)
            if v:
                v.click()   # 部分房间要交互才拉流/进房
        except Exception:
            pass
        time.sleep(2)
        self._last_frame_ts = time.time()
        # 浏览器被复用时页面会停在别人的房间上，这时候抓到的是别人的弹幕
        rid = (self.room or "").rstrip("/").rsplit("/", 1)[-1]
        try:
            url = (self._page.url or "") + " " + (self._page.title or "")
        except Exception:
            url = ""
        if rid and url and rid not in url:
            self._log(f"[warn] 浏览器不在目标房间：期望 {rid}，实际 {url.strip()[:120]}")

    def _reload(self) -> None:
        """重载页面等开播（或从断流里恢复）。hook 是 init js，会自动重新注入。"""
        try:
            self._page.run_js("location.reload()")
        except Exception as e:
            self._log(f"[wait] 重载失败: {type(e).__name__}: {e}")
        self._last_frame_ts = time.time()
        time.sleep(4)
        self._reinject()

    def _reinject(self) -> bool:
        try:
            hook = JS_HOOK.replace("__BUF_MAX__", str(BUFFER_MAX))
            r = self._page.run_js(hook)
            return r in ("ok", "already")
        except Exception as e:
            self._log(f"[warn] reinject: {type(e).__name__}: {e}")
            return False

    # ---------------------------------------------------------- 解码

    def _emit(self, kind: str, nick: str, content: str, raw: str,
              mid: str, t_ms: int) -> bool:
        """返回是否真的产出了一条（去重/噪声过滤掉的不计）。"""
        if mid:
            if mid in self._seen:
                return False
            self._seen.add(mid)
            self._seen_order.append(mid)
            if len(self._seen_order) > 20000:
                self._seen.discard(self._seen_order.pop(0))
        elif not (nick or content):
            return False   # 无 id 又无内容，纯噪声
        ts, epoch = _now()
        lat = max(0, epoch - t_ms) if t_ms > 0 else 0
        d = Danmaku(
            ts=ts,
            epoch_ms=epoch,
            room_id=self.room_id,
            msg_id=mid,
            kind=kind,
            nickname=nick,
            content=content,
            raw=raw,
            latency_ms=lat,
            platform="kuaishou",
        )
        self.stats.add(d)
        self._dispatch(d)
        return True

    def _decode_feed(self, payload: bytes, t_ms: int) -> int:
        fields = parse_fields(payload)
        self.watching = _as_str(fields, 1) or self.watching
        self.likes = _as_str(fields, 2) or self.likes

        n = 0
        # commentFeeds = 5
        for raw in _as_all(fields, 5)[:FEED_ITEMS_MAX]:
            cf = parse_fields(raw)
            u = parse_fields(_as_bytes(cf, 2))
            nick = _as_str(u, 2)
            body = _as_str(cf, 3)
            if not body and not nick:
                continue
            n += self._emit("chat", nick, body, f"{nick}：{body}", _as_str(cf, 1), t_ms)

        # systemNoticeFeeds = 11（限流提示、公告都在这）
        for raw in _as_all(fields, 11)[:FEED_ITEMS_MAX]:
            sf = parse_fields(raw)
            body = _as_str(sf, 4)
            if not body:
                continue
            u = parse_fields(_as_bytes(sf, 2))
            nick = _as_str(u, 2) or "系统消息"
            n += self._emit("system", nick, body, f"{nick}：{body}", _as_str(sf, 1), t_ms)

        # likeFeeds = 8
        for raw in _as_all(fields, 8)[:FEED_ITEMS_MAX]:
            lf = parse_fields(raw)
            u = parse_fields(_as_bytes(lf, 2))
            nick = _as_str(u, 2)
            if not nick:
                continue
            n += self._emit("like", nick, "", f"{nick} 点赞", _as_str(lf, 1), t_ms)

        # giftFeeds = 9
        for raw in _as_all(fields, 9)[:FEED_ITEMS_MAX]:
            gf = parse_fields(raw)
            u = parse_fields(_as_bytes(gf, 2))
            nick = _as_str(u, 2)
            gid = _as_int(gf, 4)
            combo = _as_int(gf, 8)
            n += self._emit("gift", nick, "", f"giftId={gid} combo={combo}", _as_str(gf, 1), t_ms)

        # shareFeeds = 12
        for raw in _as_all(fields, 12)[:FEED_ITEMS_MAX]:
            shf = parse_fields(raw)
            u = parse_fields(_as_bytes(shf, 2))
            nick = _as_str(u, 2)
            n += self._emit("system", nick, "分享了直播间", f"{nick} 分享", _as_str(shf, 1), t_ms)
        return n

    def _decode_frame(self, raw: bytes, t_ms: int) -> int:
        try:
            fields = parse_fields(raw)
        except ValueError:
            self.bad_frames += 1
            return 0
        ptype = _as_int(fields, 1)
        comp = _as_int(fields, 2)
        payload = _as_bytes(fields, 3)
        if comp == 2 and payload:
            payload = _inflate(payload)
        if ptype == PT_ERROR:
            self._log(f"[ws] 服务端错误帧: {payload[:120]!r}")
            return 0
        if ptype != PT_FEED_PUSH or not payload:
            return 0
        try:
            return self._decode_feed(payload, t_ms)
        except (ValueError, IndexError):
            self.bad_frames += 1
            return 0

    # ---------------------------------------------------------- 主循环

    def _drain_once(self) -> int:
        d = self._page.run_js(JS_DRAIN)
        if not d:
            if not self._reinject():
                return 0
            d = self._page.run_js(JS_DRAIN) or {}
        frames = d.get("frames") or []
        counts = d.get("counts") or {}
        if frames:
            # 有帧就说明连接活着；用它判断「未开播/断流」比看文本可靠
            self._last_frame_ts = time.time()
        if counts.get("drop"):
            self.stats.dropped = counts["drop"]
        n = 0
        for fr in frames:
            try:
                raw = base64.b64decode(fr.get("b64") or "")
            except Exception:
                continue
            if self.dump_dir:
                self._dump(raw)
            n += self._decode_frame(raw, int(fr.get("t") or 0))
        return n

    def _dump(self, raw: bytes) -> None:
        try:
            import os

            os.makedirs(self.dump_dir, exist_ok=True)
            self._seq += 1
            path = os.path.join(self.dump_dir, f"frame_{int(time.time() * 1000)}_{self._seq}.bin")
            with open(path, "wb") as f:
                f.write(raw)
        except Exception as e:
            self._log(f"[warn] dump: {type(e).__name__}: {e}")

    def switch_room(self, room: str) -> str:
        """运行中切直播间。只登记，采集线程下一轮自己重载页面。"""
        self._pending_room = (room or "").strip()
        return self._pending_room

    def _run(self) -> None:
        try:
            self._open()
        except Exception as e:
            self._log(f"[fatal] 打开直播间失败: {type(e).__name__}: {e}")
            return
        self._log(f"[ok] WS 监听 {self.room}")

        t_open = time.time()
        warned = False
        last_stats = time.time()
        last_frames = 0

        while not self._stop.is_set():
            try:
                if self._pending_room:
                    pend, self._pending_room = self._pending_room, None
                    try:
                        self.room = KuaishouListener._normalize_room(pend)
                        self.room_id = self.room.rstrip("/").rsplit("/", 1)[-1]
                        self._log(f"[room] 切换到 {self.room}")
                        self._reload()
                        t_open = time.time()
                        warned = False
                        last_frames = 0
                    except Exception as e:
                        self._log(f"[room] 切换失败：{type(e).__name__}: {e}")
                    continue

                n = self._drain_once()
                if n:
                    self.state = "ok"

                idle = time.time() - self._last_frame_ts
                # 未开播时页面不会建 WS；开播后必须重载才会拿到新的 websocketinfo
                if self.reload_after > 0 and idle > self.reload_after:
                    self._log(f"[wait] {idle:.0f}s 无帧，重载页面等开播/恢复")
                    self.state = "waiting"
                    self._reload()
                    t_open = time.time()
                    warned = False
                    continue

                # 长时间零帧：绝大多数情况是 websocketinfo 被风控，页面压根没连
                if time.time() - t_open > NO_WS_WARN_AFTER and not warned:
                    h = {}
                    try:
                        h = self._page.run_js(JS_HEALTH) or {}
                    except Exception:
                        pass
                    if not h.get("urls"):
                        warned = True
                        self.state = "no-ws"
                        self._log(
                            "[ws] 页面没有建立任何 WebSocket："
                            f"counts={h.get('counts')} throttle={h.get('throttle')}"
                        )
                        self._log("[ws] 这是 websocketinfo 未下发（限流/风控），不是解析问题")
                        self._log("[ws] 会按 --reload-after 自动重载；一直如此就换出口 IP")

                if time.time() - last_stats >= STATS_INTERVAL:
                    last_stats = time.time()
                    snap = self.stats.snapshot()
                    delta = snap["total"] - last_frames
                    last_frames = snap["total"]
                    extra = f" watch={self.watching} like={self.likes}" if self.watching or self.likes else ""
                    self._log(
                        f"[stats] total={snap['total']} +{delta} {snap['by_kind']} "
                        f"p50={snap['lat_p50']}ms p95={snap['lat_p95']}ms "
                        f"bad={self.bad_frames}{extra}"
                    )
                time.sleep(self.drain_interval)
            except KeyboardInterrupt:
                break
            except Exception as e:
                name = type(e).__name__
                if "ContextLost" in name or "Disconnect" in name or "TargetClosed" in name:
                    # 直播中页面断连只做「原地重载 + 重新注入」，绝不退出进程、也不重开浏览器：
                    # 重开会把整个 Edge 关掉，用户开着的页面（含中控台）会一起消失。
                    self._log(f"[reconnect] {name}，原地恢复")
                    recovered = False
                    for attempt in range(1, 4):
                        if self._stop.is_set():
                            break
                        try:
                            time.sleep(3 if attempt == 1 else 10)
                            self._page.get(self.room)
                            time.sleep(4)
                            self._reinject()
                            t_open = time.time()
                            warned = False
                            last_frames = 0
                            recovered = True
                            self._log("[reconnect] 已恢复")
                            break
                        except Exception as e2:
                            self._log(f"[reconnect] 第 {attempt} 次失败：{type(e2).__name__}")
                    if not recovered:
                        # 连续失败也不退出：保持进程活着，等下一次循环再试
                        time.sleep(10)
                else:
                    self._log(f"[warn] loop: {name}: {e}")
                    time.sleep(1)
        self._log("[stop]")


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="快手直播间弹幕（WebSocket 旁路）")
    ap.add_argument("room", nargs="?", default=DEFAULT_ROOM, help="直播间 URL 或主播 id")
    ap.add_argument("--duration", type=float, default=0, help="跑多少秒，0=一直跑")
    ap.add_argument("--out", default=DEFAULT_OUT, help="CSV 输出路径")
    ap.add_argument("--jsonl", default=None, help="同时写一份 JSONL")
    ap.add_argument("--http", type=int, default=0, help="HTTP 端口，0=不开")
    ap.add_argument("--interval", type=float, default=DRAIN_INTERVAL, help="取帧间隔秒")
    ap.add_argument("--headless", action="store_true", help="无头模式（实测更容易拿不到流）")
    ap.add_argument("--user-data", default=None, help="Chrome 用户目录（要登录态就传）")
    ap.add_argument("--dump-frames", default=None, help="把原始帧存到该目录，用于协议改版时对照")
    ap.add_argument("--reload-after", type=float, default=WAIT_LIVE_SEC,
                    help=f"多少秒无帧就重载页面等开播，0=不重载（默认 {WAIT_LIVE_SEC:.0f}）")
    ap.add_argument("--quiet", action="store_true", help="不逐条打印")
    args = ap.parse_args(argv)

    listener = KuaishouWSListener(
        room=args.room,
        drain_interval=args.interval,
        headless=args.headless,
        user_data=args.user_data,
        verbose=not args.quiet,
        dump_dir=args.dump_frames,
        reload_after=args.reload_after,
    )

    sink = CsvSink(args.out)
    jsonl = JsonlSink(args.jsonl) if args.jsonl else None
    listener.on_message(sink.write)
    if jsonl:
        listener.on_message(jsonl.write)
    if not args.quiet:
        listener.on_message(lambda d: print(d, flush=True))

    if args.http:
        serve_http(listener.stats, listener, args.http)
        print(f"[http] http://127.0.0.1:{args.http}/health", file=sys.stderr, flush=True)

    try:
        listener.start()
        t0 = time.time()
        while listener.running:
            if args.duration > 0 and time.time() - t0 >= args.duration:
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        listener.stop()
        sink.close()
        if jsonl:
            jsonl.close()
        snap = listener.stats.snapshot()
        print(
            f"[done] total={snap['total']} {snap['by_kind']} "
            f"bad_frames={listener.bad_frames} -> {args.out}",
            file=sys.stderr,
            flush=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
