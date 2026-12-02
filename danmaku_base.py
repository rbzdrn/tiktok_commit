"""弹幕监听器的公共零件：数据结构、输出管道、HTTP 接口。

各平台的采集器（抖音 / 快手）只负责「把 DOM 里的弹幕变成 Danmaku」，
其余这些跟平台无关的东西都放这儿，免得两份代码各写一遍还写成两样。

抖音版 `douyin/douyin_danmaku.py` 自己实现了数据结构与输出管道，只有浏览器配置
（`make_browser_options`）复用本文件——它现在是全仓库统一的 Edge/Chrome 入口。
"""
from __future__ import annotations

import csv
import json
import os
import queue
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, urlparse

# 消息类型。各平台能给出的种类不一样，给不出来的一律 unknown，不要硬猜。
KINDS = ("chat", "enter", "like", "gift", "follow", "system", "unknown")

CSV_FIELDS = [
    "ts", "epoch_ms", "room_id", "msg_id", "kind",
    "nickname", "content", "raw", "latency_ms",
]

EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def detect_platform(room: str) -> str | None:
    """按直播间地址判断平台，认不出（空值 / 裸房间号）返回 None。

    只看域名的 host，不看整串文本：快手房间地址的查询参数里完全可能带
    douyin.com，按子串匹配就会把平台判反。裸号码不猜，猜错会静默跑成 0 条。
    """
    s = (room or "").strip()
    if not s:
        return None
    host = (urlparse(s if "://" in s else "//" + s).hostname or "").lower()
    if host == "douyin.com" or host.endswith(".douyin.com"):
        return "douyin"
    if (host == "kuaishou.com" or host.endswith(".kuaishou.com")
            or host == "gifshow.com" or host.endswith(".gifshow.com")):
        return "kuaishou"
    return None


def _port_answers(address: str, timeout: float = 1.0) -> bool:
    """调试端口是不是真活着：TCP 连上并且 /json/version 能回包。

    只看 TCP 能不能连是不够的。浏览器被强杀后，Windows 上偶尔会留下一个
    「还在 LISTENING、TCP 能握手、但永远不回 HTTP」的僵尸 socket（实测
    netstat 里挂着 9222 LISTENING，connect 0.01 秒就成功，recv 却一直超时）。
    这种端口会被浏览器判定为「已被占用」，新实例直接退出，于是卡满 15 秒。
    """
    import socket
    import urllib.request

    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout):
            pass
    except Exception:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(f"http://{address}/json/version", timeout=timeout)
        return True
    except Exception:
        return False


def _clear_stale_debug_port(address: str) -> None:
    """调试端口被僵尸占着时，把占着它的浏览器进程收掉，让新实例能起来。

    只处理「TCP 通但 HTTP 不回」这一种情况：真正活着的浏览器（比如用户自己
    开的调试实例）会正常回包，不会走到这里，也就不会被误杀。
    """
    import socket

    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=1):
            pass
    except Exception:
        return  # 端口本来就空着，不用管
    if _port_answers(address, timeout=1.0):
        return  # 有活着的浏览器在用，别动它
    print(f"[browser] 调试端口 {address} 被残留进程占着（能连但不回包），清理后重试",
          flush=True)
    if os.name == "nt":
        import subprocess
        try:
            out = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True,
                timeout=10, errors="ignore").stdout
        except Exception:
            return
        pids = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(":" + str(port)) \
                    and parts[3].upper() == "LISTENING":
                pids.add(parts[4])
        for pid in pids:
            if pid.isdigit() and pid != "0":
                subprocess.run(["taskkill", "/F", "/PID", pid],
                               capture_output=True, timeout=10)
        time.sleep(1.0)


def launch_page(options, settle_sec: float = 3.0):
    """自己拉起浏览器，等调试端口就绪后再让 DrissionPage 附加。

    为什么不直接 ChromiumPage(options)：本机 Edge 158 + DrissionPage 4.1.1.4
    由库自己启动时，连接初始标签页会在 Page.getFrameTree 超时/断连；先 Popen
    起浏览器、等页面目标稳定再附加则稳定（实测同一套参数）。
    """
    import subprocess
    import urllib.request

    from DrissionPage import ChromiumPage

    address = getattr(options, "_address", "") or "127.0.0.1:9222"
    # 上一次异常退出留下的僵尸调试端口会让新浏览器实例起不来，先清掉。
    _clear_stale_debug_port(address)
    browser = getattr(options, "_browser_path", "") or "msedge.exe"
    args = list(getattr(options, "_arguments", []))
    if not any(a.startswith("--remote-debugging-port") for a in args):
        args.append(f"--remote-debugging-port={address.rsplit(':', 1)[-1]}")
    if "--remote-allow-origins=*" not in args:
        args.append("--remote-allow-origins=*")
    if getattr(options, "_is_headless", False):
        args.append("--headless=new")
    # 没指定用户目录时，浏览器会去复用"已经在跑的默认配置实例"，新进程只把
    # URL 转交过去就退出，--remote-debugging-port 根本不会打开（实测卡满 15
    # 秒超时）。给一个独立的配置目录，才会真的起一个新实例、开调试端口。
    if not getattr(options, "_user_data_path", None):
        fallback_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "DrissionPage", "userData")
        # 目录必须先建出来：Edge 不会替你创建多层父目录，路径不存在时它
        # 既不报错也不开调试端口，表现就是卡满 15 秒超时。
        os.makedirs(fallback_dir, exist_ok=True)
        args.append(f"--user-data-dir={fallback_dir}")
    # 必须走 ShellExecute（等价于 PowerShell 的 Start-Process）：直接 Popen 时
    # Edge 会在开放调试端口后立刻退出/标签页一直空白，CDP 永远连不上。
    def _spawn_browser() -> None:
        if os.name == "nt":
            import ctypes
            params = " ".join(f'"{a}"' if " " in a else a for a in args)
            rc = ctypes.windll.shell32.ShellExecuteW(None, "open", browser, params,
                                                     None, 1)
            if rc <= 32:
                raise OSError(f"ShellExecute 启动浏览器失败，返回码 {rc}")
        else:
            subprocess.Popen([browser, *args],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    _spawn_browser()
    # 探测调试端口时不走系统代理：本机 Fiddler 会把 127.0.0.1 也劫持成 502
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def wait_ready(seconds: float) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                opener.open(f"http://{address}/json/version", timeout=1)
                return True
            except Exception:
                time.sleep(0.3)
        return False

    if not wait_ready(15):
        # 起浏览器的那一瞬间可能正好撞上残留 socket 释放，清一次再来一轮。
        _clear_stale_debug_port(address)
        _spawn_browser()
    if not wait_ready(15):
        raise TimeoutError(
            f"浏览器调试端口 {address} 15 秒内未就绪。\n"
            f"          常见原因：浏览器已有一个用默认配置目录的实例在跑，"
            f"新进程只把网址转交过去就退出，不会开调试端口。\n"
            f"          处理：关掉所有浏览器窗口再启动，或换一个端口 --user-data 指定独立目录。")
    time.sleep(settle_sec)
    return ChromiumPage(address)


def find_edge() -> str | None:
    for p in EDGE_CANDIDATES:
        if os.path.isfile(p):
            return p
    if os.name == "nt":
        try:
            import winreg

            key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                p = winreg.QueryValueEx(k, "")[0]
                if os.path.isfile(p):
                    return p
        except OSError:
            pass
    return None


def free_tcp_port(start: int = 9222, end: int = 9260, host: str = "127.0.0.1") -> int:
    """挑一个空闲的本地端口给浏览器调试用。

    为什么必须自动挑：DrissionPage 默认 127.0.0.1:9222，而 9222 一旦有旧浏览器
    占着，新实例的 Edge 会「把网址转交给旧实例然后自己退出」——调试端口根本不开，
    上层却照样附加成功，于是**看着启动了，其实读的是上一个进程的标签页**。
    这个坑真实发生过：终端里明明输入了新房间，看板显示的还是旧房间的数据。
    """
    import socket

    for p in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, p))
            except OSError:
                continue
            return p
    raise OSError(f"{start}-{end} 内没有空闲端口，先清理残留的浏览器进程再启动")


_PROFILE_LOCKS: dict[str, Any] = {}


def _profile_in_use(path: str) -> bool:
    """有没有活着的浏览器进程正用着这个配置目录。

    光靠文件锁不够：进程被强杀时锁会释放，但浏览器进程还活着、还占着这个
    profile。这时候新实例的浏览器只会把网址转交给旧实例就退出，调试端口
    始终不开——上层看到的就是「卡 15 秒超时」或者「连上了却在读别人的页面」。
    所以这里直接翻进程命令行。
    """
    target = os.path.normcase(os.path.normpath(path))
    try:
        import psutil
    except ImportError:
        return False
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "msedge" not in name and "chrome" not in name:
                continue
            for arg in (proc.info.get("cmdline") or []):
                if arg.startswith("--user-data-dir="):
                    v = arg.split("=", 1)[1].strip('"')
                    if os.path.normcase(os.path.normpath(v)) == target:
                        return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def claim_profile(path: str) -> str:
    """占住一个浏览器配置目录；如果已经被别的进程占着，换成带后缀的新目录。

    为什么需要：Edge/Chrome 用同一个 --user-data-dir 时，第二个进程不会开新的
    调试端口，而是把网址「转交」给已经在跑的那个实例然后退出。上层照样能附加，
    结果就是**新进程读的是旧进程的标签页**，房间名对不上、数据串场。

    两道检查都要做：进程锁管「另一个 DSH 实例正在用」，进程命令行管
    「上一个实例被强杀后浏览器还活着」。少了后者，杀进程重启就会复发。
    """
    path = os.path.abspath(path)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return path
    if _profile_in_use(path):
        alt = f"{path}-{os.getpid()}"
        print(f"[browser] 配置目录 {path} 正被一个活着的浏览器占用，改用 {alt}",
              flush=True)
        os.makedirs(alt, exist_ok=True)
        return alt
    lock_path = os.path.join(path, "dsh-profile.lock")
    try:
        f = open(lock_path, "a+b")
    except OSError:
        return path
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        alt = f"{path}-{os.getpid()}"
        print(f"[browser] 配置目录被另一个实例占着，改用 {alt}", flush=True)
        os.makedirs(alt, exist_ok=True)
        return alt
    _PROFILE_LOCKS[path] = f          # 保住句柄，松开就等于放锁
    return path


def make_browser_options(*, headless: bool = False, user_data: str | None = None,
                         port: int | None = None, user_agent: str | None = None,
                         prefer_edge: bool = True):
    """各采集器统一的浏览器配置：优先 Edge，找不到再退回 Chrome。

    办公室机器多数只装 Edge，写死 Chrome 路径会直接起不来。返回
    (ChromiumOptions, 浏览器名)，调用方把名字打进日志，出问题好定位。

    不传 port 时自动挑一个空闲端口（见 free_tcp_port）——绝不能用默认的 9222：
    那个端口上只要还挂着上一个实例的浏览器，新进程就会静默接管别人的标签页。
    """
    from DrissionPage import ChromiumOptions

    if not port:
        port = free_tcp_port()
    co = ChromiumOptions()
    edge = find_edge() if prefer_edge else None
    if edge:
        co.set_browser_path(edge)
    co.set_argument("--disable-blink-features=AutomationControlled")
    co.set_argument("--mute-audio")
    # Windows 上必须关沙箱，否则页面级 CDP 完全不回包：
    # 端口能连、/json/version 能取、Target.attachToTarget 也能拿到 sessionId，
    # 但任何带 sessionId 的 Runtime.evaluate 都会超时，DrissionPage 初始化第一步
    # Page.getFrameTree 就卡死，表现为「浏览器调试端口 15 秒内未就绪」。
    # 实测 Edge 158.0.4370.45 / Chrome 158.0.8127.89 都是如此，加 --no-sandbox 后
    # 立刻恢复正常（抖音直播间能拿到 30+ 个弹幕节点）。
    # 代价：渲染进程不再隔离，只在这类本机采集脚本里可以接受。
    if sys.platform == "win32":
        co.set_argument("--no-sandbox")
    if user_agent:
        co.set_user_agent(user_agent)
    if headless:
        co.headless(True)
    if user_data:
        co.set_user_data_path(user_data)
    if port:
        co.set_local_port(port)
    return co, ("edge" if edge else "chrome")


@dataclass
class Danmaku:
    """一条弹幕。字段跟抖音版对齐，这样上层 agent 不用区分平台。"""

    ts: str
    epoch_ms: int
    room_id: str = ""
    msg_id: str = ""
    kind: str = "chat"
    nickname: str = ""
    content: str = ""
    raw: str = ""
    latency_ms: int = 0
    platform: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "epoch_ms": self.epoch_ms,
            "room_id": self.room_id,
            "msg_id": self.msg_id,
            "kind": self.kind,
            "nickname": self.nickname,
            "content": self.content,
            "raw": self.raw,
            "latency_ms": self.latency_ms,
            "platform": self.platform,
        }

    def __str__(self) -> str:
        nick = self.nickname or "-"
        body = self.content or self.raw or ""
        return f"[{self.ts}] {self.kind:<6} {nick}: {body}"


class CsvSink:
    """逐条落 CSV。每行 flush——直播中途被 Ctrl+C 是常态，缓冲区里的不能丢。"""

    def __init__(self, path: str, fields: list[str] | None = None):
        self.path = path
        self.fields = fields or CSV_FIELDS
        self._f = open(path, "w", newline="", encoding="utf-8-sig")
        self._w = csv.DictWriter(self._f, fieldnames=self.fields, extrasaction="ignore")
        self._w.writeheader()
        self._f.flush()
        self.rows = 0
        self._lock = threading.Lock()

    def write(self, d: Danmaku) -> None:
        with self._lock:
            self._w.writerow(d.to_dict())
            self._f.flush()
            self.rows += 1

    def close(self) -> None:
        try:
            self._f.close()
        except Exception:
            pass


class JsonlSink:
    def __init__(self, path: str):
        self.path = path
        self._f = open(path, "w", encoding="utf-8")
        self.rows = 0
        self._lock = threading.Lock()

    def write(self, d: Danmaku) -> None:
        with self._lock:
            self._f.write(json.dumps(d.to_dict(), ensure_ascii=False) + "\n")
            self._f.flush()
            self.rows += 1

    def close(self) -> None:
        try:
            self._f.close()
        except Exception:
            pass


class Stats:
    """监听器的计数。dashboard 和 /health 都读这个。"""

    def __init__(self, recent_max: int = 3000, lat_max: int = 500):
        self.total = 0
        self.dropped = 0
        self.reconnects = 0
        # 房间状态，由各平台监听器维护：ok / ended / throttled / stalled
        self.event = "ok"
        self.by_kind: Counter[str] = Counter()
        self.recent: deque[Danmaku] = deque(maxlen=recent_max)
        self.latencies: deque[int] = deque(maxlen=lat_max)
        self.started_at = time.time()

    def add(self, d: Danmaku) -> None:
        self.total += 1
        self.by_kind[d.kind] += 1
        self.recent.append(d)
        if d.latency_ms:
            self.latencies.append(d.latency_ms)

    @property
    def uptime_s(self) -> float:
        return time.time() - self.started_at

    def latency_percentile(self, p: float) -> int:
        if not self.latencies:
            return 0
        vals = sorted(self.latencies)
        idx = min(len(vals) - 1, int(round((p / 100.0) * (len(vals) - 1))))
        return vals[idx]

    def snapshot(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "dropped": self.dropped,
            "reconnects": self.reconnects,
            "event": self.event,
            "by_kind": dict(self.by_kind),
            "uptime_s": round(self.uptime_s, 1),
            "lat_p50": self.latency_percentile(50),
            "lat_p95": self.latency_percentile(95),
        }


def make_http_handler(get_stats: Callable[[], dict],
                      get_messages: Callable[[int, str | None], list[dict]],
                      subscribe: Callable[[], queue.Queue],
                      unsubscribe: Callable[[queue.Queue], None]):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                pass

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/health":
                return self._json(200, {"ok": True, **get_stats()})
            if u.path == "/danmaku":
                try:
                    since = int((q.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                kind = (q.get("kind") or [None])[0]
                return self._json(200, {"items": get_messages(since, kind)})
            if u.path == "/stream":
                return self._stream()
            return self._json(404, {"error": "not found"})

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = subscribe()
            try:
                last_ping = time.time()
                while True:
                    try:
                        item = q.get(timeout=1.0)
                        payload = json.dumps(item, ensure_ascii=False)
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        if time.time() - last_ping >= 15:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            last_ping = time.time()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                pass
            finally:
                unsubscribe(q)

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                self.close_connection = True

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # 客户端半路断开是常态（浏览器切页、SSE 断线），不要刷 traceback
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, OSError)):
            return
        super().handle_error(request, client_address)


def serve_http(stats: Stats, listener, port: int) -> Server:
    def get_stats() -> dict:
        return stats.snapshot()

    def get_messages(since: int, kind: str | None) -> list[dict]:
        out = []
        for d in list(stats.recent):
            if d.epoch_ms <= since:
                continue
            if kind and d.kind != kind:
                continue
            out.append(d.to_dict())
        return out

    handler = make_http_handler(get_stats, get_messages,
                                listener.subscribe, listener.unsubscribe)
    srv = Server(("127.0.0.1", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name=f"http-{port}").start()
    return srv
