"""快手直播间弹幕：纯协议直连版（不启动浏览器）。

和前两个版本的本质区别：

| 版本 | 谁握手 | 要不要浏览器 |
|---|---|---|
| kuaishou_danmaku.py（DOM） | 页面 | 要 |
| kuaishou_ws.py（旁路） | 页面 | 要 |
| **本文件** | 自己 | 不要 |

握手流程（全部 HTTP/WS，无浏览器）：

1. 请求移动版直播页 `https://m.gifshow.com/fw/live/<主播id>`，从 HTML 里抠出
   `wsFeedInfo`（包含 liveStreamId、wss 地址数组、token）。这一步绕开了网页端
   `/live_api/liveroom/websocketinfo` 的 result=2 风控。
2. 用 protobuf 拼 `CS_ENTER_ROOM{token, liveStreamId, pageId}`（SocketMessage
   payloadType=200），连上 wss 后发出去。
3. 每 20 秒发一次 `CSWebHeartbeat{timestamp}`（payloadType=1）。
4. 收二进制帧，按 SocketMessage(payloadType=310) → SCWebFeedPush 解弹幕。

协议字段与 kuaishou_ws.py 共用同一套（来源见那边的注释）。

**已知限制**：did 是匿名设备标识，被风控时会拿不到 wsFeedInfo；换 `--did` 或
换出口 IP 即可。token 有过期时间，长时间跑靠自动重连。
"""
from __future__ import annotations

import argparse
import json
import random
import re
import shlex
import sys
import threading
import time
from datetime import datetime
from queue import Empty, Queue
from typing import Callable

import requests
import websocket

from danmaku_base import CsvSink, Danmaku, JsonlSink, Stats, serve_http
from kuaishou.kuaishou_ws import (
    PT_FEED_PUSH,
    _as_all,
    _as_bytes,
    _as_int,
    _as_str,
    _inflate,
    parse_fields,
)

DEFAULT_DID = "web_d563dca728d28b00336877723e0359ed"
DEFAULT_OUT = "danmaku_ks_direct.csv"
WS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 11_0 like Mac OS X) AppleWebKit/604.1.38 "
    "(KHTML, like Gecko) Version/11.0 Mobile/15A372 Safari/604.1"
)
# falcon 签名和 UA/指纹是绑定的，必须用同一套浏览器特征，别拿移动端 UA 去打网页版接口
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
HEARTBEAT_INTERVAL = 20.0
STATS_INTERVAL = 10.0
RECV_TIMEOUT = 5.0

PT_HEARTBEAT = 1
PT_ENTER_ROOM = 200


# ---------------------------------------------------------------- protobuf 编码

def enc_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def enc_str(no: int, text: str) -> bytes:
    raw = text.encode()
    return enc_varint((no << 3) | 2) + enc_varint(len(raw)) + raw


def enc_uint(no: int, value: int) -> bytes:
    return enc_varint(no << 3) + enc_varint(value)


def enc_msg(no: int, body: bytes) -> bytes:
    return enc_varint((no << 3) | 2) + enc_varint(len(body)) + body


def build_enter_room(live_stream_id: str, token: str, page_id: str) -> bytes:
    payload = enc_str(1, token) + enc_str(2, live_stream_id) + enc_str(7, page_id)
    return enc_uint(1, PT_ENTER_ROOM) + enc_uint(2, 1) + enc_msg(3, payload)


def build_heartbeat() -> bytes:
    payload = enc_uint(1, int(time.time() * 1000))
    return enc_uint(1, PT_HEARTBEAT) + enc_uint(2, 1) + enc_msg(3, payload)


def make_page_id() -> str:
    """客户端标识，纯随机，服务端只当连接 id 用。"""
    charset = "bjectSymhasOwnProp-0123456789ABCDEFGHIJKLMNQRTUVWXYZ_dfgiklquvxz"
    return "".join(random.choice(charset) for _ in range(16)) + "_" + str(int(time.time() * 1000))


def _now() -> tuple[str, int]:
    t = time.time()
    return datetime.fromtimestamp(t).strftime("%H:%M:%S"), int(t * 1000)


def _walk(obj):
    """递归遍历 dict/list，产出 (key, value)。用来容忍接口字段名的小改动。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


# ---------------------------------------------------------------- 客户端

class KuaishouDirectClient:
    def __init__(
        self,
        room: str,
        did: str = DEFAULT_DID,
        verbose: bool = True,
        on_message: Callable[[Danmaku], None] | None = None,
        dump_dir: str | None = None,
        ws_url: str = "",
        stream_id: str = "",
        token: str = "",
        cookie: str = "",
        falcon: str = "",
        curl: str = "",
        ua: str = "",
    ):
        self.rid = (room or "").strip().rstrip("/").rsplit("/", 1)[-1]
        self.did = did
        self.verbose = verbose
        self.dump_dir = dump_dir
        # 手动传入三者可跳过 HTTP 谈判（网页 F12 里能抓到，便于在限流期验证）
        self._ws_url_override = ws_url
        self._stream_override = stream_id
        self._token_override = token
        # 从浏览器复制的 Cookie 和 __NS_hxfalcon，用于直接打 websocketinfo
        self.cookie = cookie
        self.falcon = falcon
        # 整条 Copy as cURL（或 @文件），比手拼 header 靠谱：它自带 caver 和配套 UA
        self.curl = curl
        self.ua = ua

        self.stats = Stats()
        self.state = "starting"
        self.watching = ""
        self.likes = ""
        self.bad_frames = 0
        self.ws_url = ""
        self.token = ""

        self._callbacks: list[Callable[[Danmaku], None]] = []
        self._subs: list[Queue] = []
        self._subs_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws = None
        self._seq = 0
        self._seen: set[str] = set()
        self._seen_order: list[str] = []
        if on_message:
            self._callbacks.append(on_message)

    # ---------------------------------------------------------- 基础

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

    # ---------------------------------------------------------- 谈判

    def fetch_ws_info(self) -> tuple[str, str, str]:
        """返回 (wss 地址, liveStreamId, token)。全流程唯一的 HTTP 步骤。

        两条路：
        1. 给了 cookie + falcon → 直接打网页版 websocketinfo（字段明确，推荐）；
        2. 否则退回移动页抠 wsFeedInfo（老方案，页面改版后大概率失效）。
        """
        if self._ws_url_override and self._stream_override and self._token_override:
            return self._ws_url_override, self._stream_override, self._token_override
        if self.curl:
            return self._fetch_from_curl()
        if self.cookie and self.falcon:
            return self._fetch_web_api()
        return self._fetch_mobile_page()

    def _fetch_web_api(self) -> tuple[str, str, str]:
        """网页版 websocketinfo。falcon 是页面 JS 生成的签名参数，只能从浏览器拿。"""
        url = "https://live.kuaishou.com/live_api/liveroom/websocketinfo"
        headers = {
            "User-Agent": self.ua or WEB_UA,
            "Referer": f"https://live.kuaishou.com/u/{self.rid}",
            "Cookie": self.cookie,
        }
        r = requests.get(url, params={"__NS_hxfalcon": self.falcon}, headers=headers, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"websocketinfo HTTP {r.status_code}")
        try:
            body = r.json()
        except ValueError as e:
            raise RuntimeError(f"websocketinfo 返回非 JSON：{r.text[:120]}") from e
        return self._parse_ws_info(body)

    def _fetch_from_curl(self) -> tuple[str, str, str]:
        """把 DevTools 的「Copy as cURL」原样传进来，URL 和 header 都照搬。

        自己拼 header 很容易漏掉 caver，或者 UA 与生成 falcon 时不一致，
        结果就是 result=2；照抄整条命令能把这些坑一次性避开。
        """
        text = self.curl.strip().lstrip("\ufeff")
        if text.startswith("@"):
            with open(text[1:], encoding="utf-8-sig") as f:
                text = f.read().strip()
        # PowerShell / bash 复制出来的多行命令带续行符
        text = text.replace("\\\r\n", " ").replace("\\\n", " ").replace("^\r\n", " ")
        if text.lower().startswith("curl "):
            text = text[5:]
        try:
            parts = shlex.split(text, posix=True)
        except ValueError as e:
            raise RuntimeError(f"--curl 解析失败：{e}") from e

        url, headers = "", {}
        i = 0
        while i < len(parts):
            p = parts[i]
            nxt = parts[i + 1] if i + 1 < len(parts) else ""
            if p in ("-H", "--header") and nxt:
                k, _, v = nxt.partition(":")
                headers[k.strip()] = v.strip()
                i += 2
            elif p in ("-b", "--cookie") and nxt:
                headers["Cookie"] = nxt
                i += 2
            elif p in ("-A", "--user-agent") and nxt:
                headers["User-Agent"] = nxt
                i += 2
            elif p in ("-e", "--referer") and nxt:
                headers["Referer"] = nxt
                i += 2
            elif p == "--url" and nxt:
                url = nxt
                i += 2
            elif p.startswith("-"):
                i += 1
            else:
                url = url or p
                i += 1

        if not url:
            raise RuntimeError("--curl 里没找到 URL")
        if "websocketinfo" not in url:
            raise RuntimeError("--curl 指向的不是 websocketinfo，请在 DevTools 里右键那条请求再 Copy as cURL")
        # 请求 URL 里本来就有 liveStreamId，响应不回传时拿它兜底
        from urllib.parse import parse_qs, urlsplit

        if not self._stream_override:
            sid = (parse_qs(urlsplit(url).query).get("liveStreamId") or [""])[0]
            if sid:
                self._stream_override = sid
        # 握手时沿用同一套 UA/Cookie，别谈判用桌面、连 WS 又切回移动端
        if headers.get("Cookie") and not self.cookie:
            self.cookie = headers["Cookie"]
        if headers.get("User-Agent") and not self.ua:
            self.ua = headers["User-Agent"]
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"websocketinfo HTTP {r.status_code}")
        try:
            body = r.json()
        except ValueError as e:
            raise RuntimeError(f"websocketinfo 返回非 JSON：{r.text[:120]}") from e
        return self._parse_ws_info(body)

    def _parse_ws_info(self, body: dict) -> tuple[str, str, str]:
        data = body.get("data") or {}
        result = data.get("result")
        if result in (400002, 400004, 400005):
            raise RuntimeError(
                f"websocketinfo result={result}：需要人机验证（滑块），该 IP 已被风控。"
                "在浏览器里完成验证后重新抓 curl，或换出口 IP"
            )
        if result != 1:
            raise RuntimeError(
                f"websocketinfo result={result}（1=成功，2=未下发/风控；"
                "多半是 falcon 过期，或 UA 与生成签名时不一致）"
            )

        # 键名不可靠（实测成功响应里没有 webSocketUrls），直接按值找 wss 地址；
        # 顺手保留键名匹配，兼容老版本。
        urls: list[str] = []
        stream_id = ""
        token = ""
        for k, v in _walk(data):
            lk = str(k).lower()
            if isinstance(v, str) and v.startswith("wss://"):
                urls.append(v)
            elif isinstance(v, list):
                urls.extend(x for x in v if isinstance(x, str) and x.startswith("wss://"))
            elif "websocketurl" in lk:
                if isinstance(v, str):
                    urls.append(v)
                elif isinstance(v, list):
                    urls.extend(x for x in v if isinstance(x, str))
            elif lk in ("livestreamid", "streamid") and isinstance(v, str) and not stream_id:
                stream_id = v
            elif lk == "token" and isinstance(v, str) and not token:
                token = v
        # 请求里本来就带了 liveStreamId，响应不回传时用它兜底
        stream_id = stream_id or self._stream_override
        if not urls or not token or not stream_id:
            raise RuntimeError(f"websocketinfo 字段不全：{str(data)[:300]}")
        return urls[0], stream_id, token

    def _fetch_mobile_page(self) -> tuple[str, str, str]:
        url = f"https://m.gifshow.com/fw/live/{self.rid}"
        headers = {"User-Agent": WS_UA, "Cookie": f"did={self.did}"}
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"直播页 HTTP {r.status_code}")
        text = r.text
        if "直播已结束" in text or "直播不存在" in text:
            self.state = "ended"
            raise RuntimeError("直播间未开播或已结束")

        m = re.search(r'"wsFeedInfo":(\{.*?\}),"liveExist', text)
        if not m:
            m = re.search(r'wsFeedInfo"?\s*[:=]\s*(\{.*?\})\s*,\s*"liveExist', text)
        if not m:
            raise RuntimeError("页面里找不到 wsFeedInfo（移动页已改版，改用 --cookie + --falcon）")
        try:
            info = json.loads(m.group(1))
        except json.JSONDecodeError as e:
            raise RuntimeError(f"wsFeedInfo 不是合法 JSON：{e}") from e

        stream_id = info.get("liveStreamId") or next(iter(info.values()), "")
        urls = info.get("webSocketUrls") or info.get("websocketUrls") or []
        token = info.get("token") or ""
        if not urls or not token or not stream_id:
            raise RuntimeError(f"wsFeedInfo 字段不全：{list(info)[:8]}")
        return urls[0], stream_id, token

    # ---------------------------------------------------------- 解码

    def _emit(self, kind: str, nick: str, content: str, raw: str,
              mid: str, t_ms: int) -> bool:
        if mid:
            if mid in self._seen:
                return False
            self._seen.add(mid)
            self._seen_order.append(mid)
            if len(self._seen_order) > 20000:
                self._seen.discard(self._seen_order.pop(0))
        elif not (nick or content):
            return False
        ts, epoch = _now()
        lat = max(0, epoch - t_ms) if t_ms > 0 else 0
        d = Danmaku(
            ts=ts, epoch_ms=epoch, room_id=self.rid, msg_id=mid, kind=kind,
            nickname=nick, content=content, raw=raw, latency_ms=lat, platform="kuaishou",
        )
        self.stats.add(d)
        self._dispatch(d)
        return True

    def _decode_feed(self, payload: bytes, t_ms: int) -> int:
        fields = parse_fields(payload)
        self.watching = _as_str(fields, 1) or self.watching
        self.likes = _as_str(fields, 2) or self.likes
        n = 0
        for raw in _as_all(fields, 5):
            cf = parse_fields(raw)
            u = parse_fields(_as_bytes(cf, 2))
            nick, body = _as_str(u, 2), _as_str(cf, 3)
            if not body and not nick:
                continue
            n += self._emit("chat", nick, body, f"{nick}：{body}", _as_str(cf, 1), t_ms)
        for raw in _as_all(fields, 11):
            sf = parse_fields(raw)
            body = _as_str(sf, 4)
            if not body:
                continue
            u = parse_fields(_as_bytes(sf, 2))
            nick = _as_str(u, 2) or "系统消息"
            n += self._emit("system", nick, body, f"{nick}：{body}", _as_str(sf, 1), t_ms)
        for raw in _as_all(fields, 8):
            lf = parse_fields(raw)
            u = parse_fields(_as_bytes(lf, 2))
            nick = _as_str(u, 2)
            if nick:
                n += self._emit("like", nick, "", f"{nick} 点赞", _as_str(lf, 1), t_ms)
        for raw in _as_all(fields, 9):
            gf = parse_fields(raw)
            u = parse_fields(_as_bytes(gf, 2))
            nick = _as_str(u, 2)
            gid, combo = _as_int(gf, 4), _as_int(gf, 8)
            n += self._emit("gift", nick, "", f"giftId={gid} combo={combo}", _as_str(gf, 1), t_ms)
        for raw in _as_all(fields, 12):
            shf = parse_fields(raw)
            u = parse_fields(_as_bytes(shf, 2))
            nick = _as_str(u, 2)
            n += self._emit("system", nick, "分享了直播间", f"{nick} 分享", _as_str(shf, 1), t_ms)
        return n

    def _decode_frame(self, raw: bytes, t_ms: int) -> int:
        try:
            fields = parse_fields(raw)
        except ValueError as e:
            self.bad_frames += 1
            self._log(f"[warn] 解不开的帧 {len(raw)}B ({e}): {raw[:16].hex()}")
            return 0
        ptype = _as_int(fields, 1)
        if _as_int(fields, 2) == 2:
            payload = _inflate(_as_bytes(fields, 3))
        else:
            payload = _as_bytes(fields, 3)
        if ptype != PT_FEED_PUSH or not payload:
            return 0
        if self.dump_dir:
            self._dump(raw)
        try:
            return self._decode_feed(payload, t_ms)
        except (ValueError, IndexError):
            self.bad_frames += 1
            return 0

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

    # ---------------------------------------------------------- 主循环

    def _connect(self) -> None:
        self.ws_url, stream_id, self.token = self.fetch_ws_info()
        self._log(f"[ws] {self.ws_url[:80]} stream={stream_id[:12]}…")
        ua = self.ua or (WEB_UA if self.cookie else WS_UA)
        header = [f"User-Agent: {ua}", "Origin: https://live.kuaishou.com"]
        if self.cookie:
            header.append(f"Cookie: {self.cookie}")
        self._ws = websocket.create_connection(
            self.ws_url, timeout=RECV_TIMEOUT, header=header,
        )
        self._ws.send_binary(build_enter_room(stream_id, self.token, make_page_id()))
        self._ws.send_binary(build_heartbeat())
        self._log("[ok] 已进房，等弹幕")

    def _run(self) -> None:
        backoff = 3
        while not self._stop.is_set():
            try:
                self._connect()
                self.state = "ok"
                last_hb = time.time()
                last_stats = time.time()
                while not self._stop.is_set():
                    if time.time() - last_hb >= HEARTBEAT_INTERVAL:
                        self._ws.send_binary(build_heartbeat())
                        last_hb = time.time()
                    try:
                        op, data = self._ws.recv_data()
                    except websocket.WebSocketTimeoutException:
                        data = None
                    except Exception as e:
                        self._log(f"[ws] 断开: {type(e).__name__}: {e}")
                        break
                    if data and isinstance(data, (bytes, bytearray)):
                        self._decode_frame(bytes(data), int(time.time() * 1000))
                    if time.time() - last_stats >= STATS_INTERVAL:
                        last_stats = time.time()
                        snap = self.stats.snapshot()
                        extra = f" watch={self.watching} like={self.likes}" if self.watching or self.likes else ""
                        self._log(
                            f"[stats] total={snap['total']} {snap['by_kind']} "
                            f"bad={self.bad_frames}{extra}"
                        )
                self._close_ws()
                backoff = 3
            except KeyboardInterrupt:
                break
            except Exception as e:
                self.state = "error"
                self._log(f"[fatal] {type(e).__name__}: {e}")
                self._close_ws()
                # 手动参数（curl / cookie+falcon / 三件套）是一次性的，重试只会
                # 拿过期签名反复打接口、加速触发滑块，直接停。
                if self.curl or (self.cookie and self.falcon) or (
                    self._ws_url_override and self.token
                ):
                    self._log("[stop] 签名/令牌是一次性的，不自动重试；重新抓一份再跑")
                    break
                self.stats.reconnects += 1
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 30)
        self._log("[stop]")

    def _close_ws(self) -> None:
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass
        self._ws = None

    def start(self) -> "KuaishouDirectClient":
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ks-direct")
        self._thread.start()
        return self

    def stop(self, timeout: float = 8.0) -> None:
        self._stop.set()
        self._close_ws()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="快手直播间弹幕（纯协议直连，无浏览器）")
    ap.add_argument("room", help="直播间 URL 或主播 id")
    ap.add_argument("--did", default=DEFAULT_DID, help="匿名设备 id（被封就换一个）")
    ap.add_argument("--duration", type=float, default=0, help="跑多少秒，0=一直跑")
    ap.add_argument("--out", default=DEFAULT_OUT, help="CSV 输出路径")
    ap.add_argument("--jsonl", default=None, help="同时写一份 JSONL")
    ap.add_argument("--http", type=int, default=0, help="HTTP 端口，0=不开")
    ap.add_argument("--dump-frames", default=None, help="原始帧落盘目录")
    ap.add_argument("--ws-url", default="", help="手动指定 wss 地址（跳过 HTTP 谈判）")
    ap.add_argument("--stream-id", default="", help="手动指定 liveStreamId")
    ap.add_argument("--token", default="", help="手动指定 token")
    ap.add_argument("--cookie", default="", help="浏览器复制的整条 Cookie，配合 --falcon 直接谈判")
    ap.add_argument("--falcon", default="", help="请求里的 __NS_hxfalcon 值（DevTools 里复制）")
    ap.add_argument("--curl", default="", help="DevTools 里 websocketinfo 那条的 Copy as cURL（或 @文件）")
    ap.add_argument("--ua", default="", help="谈判用的 User-Agent，默认桌面 Edge/Chrome")
    ap.add_argument("--quiet", action="store_true", help="不逐条打印")
    args = ap.parse_args(argv)

    client = KuaishouDirectClient(
        room=args.room, did=args.did, verbose=not args.quiet, dump_dir=args.dump_frames,
        ws_url=args.ws_url, stream_id=args.stream_id, token=args.token,
        cookie=args.cookie, falcon=args.falcon, curl=args.curl, ua=args.ua,
    )

    sink = CsvSink(args.out)
    jsonl = JsonlSink(args.jsonl) if args.jsonl else None
    client.on_message(sink.write)
    if jsonl:
        client.on_message(jsonl.write)
    if not args.quiet:
        client.on_message(lambda d: print(d, flush=True))

    if args.http:
        serve_http(client.stats, client, args.http)
        print(f"[http] http://127.0.0.1:{args.http}/health", file=sys.stderr, flush=True)

    try:
        client.start()
        t0 = time.time()
        while client.running:
            if args.duration > 0 and time.time() - t0 >= args.duration:
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        client.stop()
        sink.close()
        if jsonl:
            jsonl.close()
        snap = client.stats.snapshot()
        print(
            f"[done] total={snap['total']} {snap['by_kind']} bad_frames={client.bad_frames} "
            f"state={client.state} -> {args.out}",
            file=sys.stderr,
            flush=True,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
