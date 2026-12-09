"""
拼多多客服对话实时查看器
========================

方案 B（浏览器桥）的落地实现：

- 用项目已有的持久化登录态启动本机浏览器（Chrome/Edge），打开拼多多商家客服工作台
  https://mms.pinduoduo.com/chat-merchant/index.html
- 通过 CDP 监听该页面建立的 WebSocket（wss://m-ws.pinduoduo.com/），
  直接解析服务端推送的聊天报文，不依赖易碎的 DOM 选择器
- 消息进入内存缓冲，由本地 HTTP 服务（仅 127.0.0.1）提供给查看页面轮询
- 只读旁路：不影响现有自动回复链路，也不修改抖音通道

用法
----
    # 列出可用账号
    python -m viewer.pdd_live --list

    # 启动（默认取数据库里第一个拼多多账号）
    python -m viewer.pdd_live

    # 指定账号与端口
    python -m viewer.pdd_live --account 123456:789 --port 8788

启动后终端会打印带 token 的本地地址，用浏览器打开即可。
如果弹出的浏览器窗口显示登录页，请手动完成登录，页面会自动进入实时状态。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 初始化顺序与 app.py 保持一致
from config import config as _app_config  # noqa: E402
from core.di_container import configure_standard_services  # noqa: E402

configure_standard_services(_app_config)

# pdd_login 在 import 阶段会设置 PLAYWRIGHT_BROWSERS_PATH，必须先于 playwright 导入
from Channel.pinduoduo.pdd_login import PDDLogin  # noqa: E402
from database import db_manager  # noqa: E402

CHAT_URL = "https://mms.pinduoduo.com/chat-merchant/index.html"
VIEWER_HTML = Path(__file__).resolve().parent / "pdd_chat_viewer.html"

# 需要在页面里呈现的消息类型：文本/图片/表情/订单卡片/视频/转接/商品卡/撤回
VISIBLE_TYPES = {0, 1, 5, 8, 14, 24, 64, 1002}
# 明确忽略的系统类消息：已读同步、系统提示、机器人提示、来源提示、素材回执、FAQ 菜单
IGNORED_TYPES = {20, 30, 31, 41, 56, 97}
MAX_MESSAGES_PER_CONVERSATION = 400


def _now() -> float:
    return time.time()


def _normalize_ts(value) -> float:
    """把服务端时间戳（秒或毫秒）统一成秒。"""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return _now()
    if ts > 1e11:  # 毫秒
        ts /= 1000.0
    if ts <= 0 or ts > _now() + 86400:
        return _now()
    return ts


class ChatBuffer:
    """按会话聚合消息的线程安全内存缓冲。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._seq = 0
        self._conversations: dict[str, dict] = {}

    def add(
        self,
        buyer_uid: str,
        role: str,
        text: str,
        nickname: str = "",
        ts: float | None = None,
        kind: str = "text",
    ) -> bool:
        text = (text or "").strip()
        if not buyer_uid or not text:
            return False

        key = f"pdd:{buyer_uid}"
        messages = self._conversations.get(key, {}).get("messages")

        # 平台可能重复推送同一帧；客服回复也可能同时被 HTTP 请求与 WS 回显捕获
        if messages:
            for item in list(messages)[-5:]:
                if (
                    item["role"] == role
                    and item["text"] == text
                    and (ts or _now()) - item["ts"] < 8
                ):
                    return False

        with self._lock:
            conv = self._conversations.setdefault(
                key,
                {
                    "key": key,
                    "uid": buyer_uid,
                    "name": nickname or buyer_uid,
                    "messages": deque(maxlen=MAX_MESSAGES_PER_CONVERSATION),
                    "total": 0,
                    "last_text": "",
                    "last_ts": 0.0,
                    "updated_at": 0.0,
                },
            )
            if nickname and role == "user":
                conv["name"] = nickname

            self._seq += 1
            seq = self._seq
            msg_ts = ts or _now()
            conv["messages"].append(
                {"seq": seq, "role": role, "text": text, "ts": msg_ts, "kind": kind}
            )
            conv["total"] += 1
            conv["last_text"] = text
            conv["last_ts"] = msg_ts
            conv["updated_at"] = _now()
            return True

    def conversations(self) -> list[dict]:
        with self._lock:
            items = []
            for conv in self._conversations.values():
                items.append(
                    {
                        "key": conv["key"],
                        "uid": conv["uid"],
                        "name": conv["name"],
                        "last_text": conv["last_text"],
                        "last_ts": conv["last_ts"],
                        "updated_at": conv["updated_at"],
                        "total": conv["total"],
                    }
                )
            items.sort(key=lambda x: x["updated_at"], reverse=True)
            return items

    def messages(self, key: str, after_seq: int) -> dict:
        with self._lock:
            conv = self._conversations.get(key)
            if not conv:
                return {"key": key, "name": "", "messages": [], "next_seq": after_seq}
            data = [m for m in conv["messages"] if m["seq"] > after_seq]
            return {
                "key": key,
                "name": conv["name"],
                "messages": data,
                "next_seq": data[-1]["seq"] if data else after_seq,
            }


class LiveStatus:
    def __init__(self, account: str, shop_name: str) -> None:
        self._lock = threading.Lock()
        self._data = {
            "state": "starting",
            "detail": "正在启动浏览器…",
            "account": account,
            "shop_name": shop_name,
            "chat_url": CHAT_URL,
            "last_frame_at": 0.0,
        }

    def update(self, **kwargs) -> None:
        with self._lock:
            self._data.update(kwargs)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._data)


def _render_text(pdd) -> tuple[str, str]:
    """把 PDDChatMessage 渲染成可读文本，返回 (文本, 类型标签)。"""
    ctx_name = getattr(getattr(pdd, "user_msg_type", None), "name", "") or ""
    content = getattr(pdd, "content", None)

    if ctx_name in ("TEXT", "MALL_CS"):
        return (str(content) if content else "", "text")
    if ctx_name == "IMAGE":
        return ("[图片]", "media")
    if ctx_name == "VIDEO":
        return ("[视频]", "media")
    if ctx_name == "EMOTION":
        extra = f" {content}" if isinstance(content, str) and content else ""
        return (f"[表情]{extra}", "media")
    if ctx_name in ("GOODS_INQUIRY", "GOODS_CARD", "GOODS_SPEC"):
        if isinstance(content, dict):
            name = content.get("goods_name") or content.get("title") or ""
            return (f"[商品] {name}".strip(), "card")
        return ("[商品]", "card")
    if ctx_name == "ORDER_INFO":
        if isinstance(content, dict):
            oid = content.get("order_id") or ""
            return (f"[订单] {oid}".strip(), "card")
        return ("[订单]", "card")
    if ctx_name == "TRANSFER":
        desc = content.get("description") if isinstance(content, dict) else ""
        return (f"[会话转接] {desc or ''}".strip(), "system")
    if ctx_name == "WITHDRAW":
        return ("[消息已撤回]", "system")
    return ("", "")


class PddChatBridge:
    """Playwright 浏览器桥：打开客服工作台并通过 CDP 采集 WebSocket 聊天报文。"""

    def __init__(
        self,
        account: dict,
        buffer: ChatBuffer,
        status: LiveStatus,
        headless: bool = False,
    ) -> None:
        self.account = account
        self.buffer = buffer
        self.status = status
        self.headless = headless
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._attached: set[int] = set()
        self._frames = 0

    # ---------------- 生命周期 ----------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._thread_main, name="pdd-chat-bridge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        """等待浏览器桥退出，确保 async_playwright 上下文关闭时一并关掉浏览器。"""
        if self._thread is not None:
            self._thread.join(timeout)

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as exc:  # 浏览器被手动关闭等
            self.status.update(state="error", detail=f"浏览器桥退出：{type(exc).__name__}")

    async def _run(self) -> None:
        from playwright.async_api import async_playwright

        shop_id = self.account.get("shop_id")
        user_id = self.account.get("user_id")
        profile_scope = f"pinduoduo:{shop_id}:{user_id}"
        login = PDDLogin(
            name=self.account.get("username") or "",
            password=self.account.get("password") or "",
            profile_scope=profile_scope,
        )

        async with async_playwright() as pw:
            user_data_dir = str(login._profile_dir(profile_scope))
            context = await login._launch_context(pw, user_data_dir, headless=self.headless)

            context.on("page", self._attach_page)
            page = context.pages[0] if context.pages else await context.new_page()
            self._attach_page(page)

            try:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=90000)
            except Exception:
                # 登录页或网络慢时仍继续轮询状态，由用户手动完成登录
                pass

            self.status.update(state="loading", detail="等待客服工作台加载…")

            while not self._stop.is_set():
                try:
                    if page.is_closed():
                        self.status.update(state="closed", detail="浏览器窗口已关闭")
                        break
                    url = page.url or ""
                    if "login" in url.lower():
                        self.status.update(
                            state="waiting_login",
                            detail="请在浏览器窗口中完成拼多多商家登录",
                        )
                    elif "chat-merchant" in url:
                        snap = self.status.snapshot()
                        if snap["state"] != "live":
                            self.status.update(state="live", detail="已连接客服工作台")
                    else:
                        self.status.update(state="loading", detail="正在打开客服工作台…")
                except Exception:
                    pass
                await asyncio.sleep(1.5)

            self.status.update(state="closed", detail="查看器已停止")

    # ---------------- CDP 采集 ----------------

    def _attach_page(self, page) -> None:
        if id(page) in self._attached:
            return
        self._attached.add(id(page))
        try:
            # 直接用 Playwright 的 WebSocket 事件，比 CDP 会话更稳定：
            # CDP 会话对象一旦被回收，监听器就会静默失效。
            page.on("websocket", self._on_page_websocket)
            page.on("request", self._on_page_request)
        except Exception:
            return

    def _on_page_websocket(self, ws) -> None:
        try:
            ws.on("framereceived", self._on_ws_payload)
            self.status.update(state="live", detail="已建立客服工作台连接，等待消息…")
        except Exception:
            return

    def _on_ws_payload(self, payload) -> None:
        try:
            text = payload if isinstance(payload, str) else payload.decode("utf-8", "ignore")
            if not text.startswith("{"):
                return
            data = json.loads(text)
        except Exception:
            return
        self._frames += 1
        if self._frames == 1:
            self.status.update(last_frame_at=_now())
        self._handle_push(data)

    def _on_page_request(self, request) -> None:
        """捕获在本页面手动发出的客服回复（我们自己的自动回复走独立 HTTP，不经过这里）。"""
        try:
            if "/plateau/chat/send_message" not in (request.url or ""):
                return
            body = request.post_data
            if not body:
                return
            data = json.loads(body)
            message = ((data.get("data") or {}).get("message")) or {}
            text = message.get("content")
            to_uid = ((data.get("data") or {}).get("to") or {}).get("uid")
            if isinstance(text, str) and text.strip() and to_uid:
                if self.buffer.add(str(to_uid), "agent", text):
                    self.status.update(last_frame_at=_now())
        except Exception:
            return

    def _handle_push(self, data: dict) -> None:
        if not isinstance(data, dict) or data.get("response") != "push":
            return
        envelope = data.get("message")
        if not isinstance(envelope, dict):
            return
        msg_type = envelope.get("type")
        if msg_type in IGNORED_TYPES or msg_type not in VISIBLE_TYPES:
            return

        try:
            from Channel.pinduoduo.pdd_message import PDDChatMessage

            pdd = PDDChatMessage(data)
        except Exception:
            return

        origin = getattr(getattr(pdd, "origin", None), "value", "unknown")
        role = {"customer": "user", "merchant": "agent"}.get(origin, "system")
        if role == "system" and msg_type != 24:
            return

        text, kind = _render_text(pdd)
        if not text:
            return

        from_uid = envelope.get("from", {}).get("uid") or getattr(pdd, "from_uid", None)
        to_uid = envelope.get("to", {}).get("uid") or getattr(pdd, "to_uid", None)
        buyer_uid = from_uid if role == "user" else to_uid
        if not buyer_uid:
            return

        nickname = envelope.get("nickname") if role == "user" else ""
        ts = _normalize_ts(envelope.get("ts") or envelope.get("time"))

        if self.buffer.add(str(buyer_uid), role, text, nickname or "", ts, kind):
            self.status.update(last_frame_at=_now(), state="live", detail="已连接客服工作台")


# ---------------------------------------------------------------------------
# 本地查看服务
# ---------------------------------------------------------------------------


class ViewerHandler(BaseHTTPRequestHandler):
    buffer: ChatBuffer
    status: LiveStatus
    token: str = ""
    shutdown_event: threading.Event | None = None

    def log_message(self, fmt, *args):  # 静音访问日志
        return

    def _authorized(self) -> bool:
        if not self.token:
            return True
        header = self.headers.get("X-Token") or ""
        query = parse_qs(urlparse(self.path).query)
        return header == self.token or (query.get("token") or [""])[0] == self.token

    def _send_json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.exists():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/pdd_chat_viewer.html"):
            if not self._authorized() and self.token:
                self.send_error(403, "token required")
                return
            self._send_file(VIEWER_HTML)
            return

        if not self._authorized():
            self._send_json({"error": "forbidden"}, 403)
            return

        if parsed.path == "/api/status":
            self._send_json(self.status.snapshot())
            return

        if parsed.path == "/api/conversations":
            self._send_json(
                {
                    "conversations": self.buffer.conversations(),
                    "server_time": _now(),
                }
            )
            return

        if parsed.path == "/api/messages":
            query = parse_qs(parsed.query)
            key = (query.get("key") or [""])[0]
            try:
                after_seq = int((query.get("after_seq") or ["0"])[0])
            except ValueError:
                after_seq = 0
            self._send_json(self.buffer.messages(key, after_seq))
            return

        self.send_error(404)

    def do_POST(self):  # noqa: N802
        """停止自动回复时由主程序调用，关闭浏览器并退出查看器进程。"""
        if not self._authorized():
            self._send_json({"error": "forbidden"}, 403)
            return
        if urlparse(self.path).path != "/api/shutdown":
            self.send_error(404)
            return
        self._send_json({"ok": True})
        if self.shutdown_event is not None:
            self.shutdown_event.set()


def list_accounts() -> list[dict]:
    try:
        return db_manager.get_all_accounts_with_details() or []
    except Exception:
        return []


def pick_account(selector: str | None) -> dict | None:
    accounts = [a for a in list_accounts() if a.get("channel_name") == "pinduoduo"]
    if not accounts:
        return None
    if not selector:
        return accounts[0]
    for acc in accounts:
        if f"{acc.get('shop_id')}:{acc.get('user_id')}" == selector:
            return acc
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="拼多多客服对话实时查看器")
    parser.add_argument("--account", help="账号 shop_id:user_id，不传则用第一个拼多多账号")
    parser.add_argument("--port", type=int, default=8788, help="本地页面端口，默认 8788")
    parser.add_argument("--token", default="", help="访问 token，不传则随机生成")
    parser.add_argument("--headless", action="store_true", help="无头模式（看不到登录窗口）")
    parser.add_argument("--list", action="store_true", help="列出可用账号后退出")
    parser.add_argument("--no-bridge", action="store_true", help="只启动页面服务，不打开浏览器")
    parser.add_argument("--no-open", action="store_true", help="不自动打开查看页面")
    args = parser.parse_args()

    accounts = [a for a in list_accounts() if a.get("channel_name") == "pinduoduo"]
    if args.list:
        if not accounts:
            print("数据库中没有拼多多账号")
            return
        print(f"{'shop_id:user_id':<28} {'店铺':<24} 登录名")
        for acc in accounts:
            key = f"{acc.get('shop_id')}:{acc.get('user_id')}"
            print(f"{key:<28} {(acc.get('shop_name') or ''):<24} {acc.get('username') or ''}")
        return

    account = pick_account(args.account)
    if not account and not args.no_bridge:
        print("未找到可用的拼多多账号，请先运行 --list 确认，或使用 --no-bridge 只查看页面。")
        return

    if account:
        account_key = f"{account.get('shop_id')}:{account.get('user_id')}"
        shop_name = account.get("shop_name") or ""
    else:
        account_key, shop_name = "-", ""

    buffer = ChatBuffer()
    status = LiveStatus(account_key, shop_name)
    if args.no_bridge:
        status.update(state="closed", detail="未启动浏览器桥（--no-bridge）")

    token = args.token or secrets.token_urlsafe(9)
    shutdown_event = threading.Event()
    ViewerHandler.buffer = buffer
    ViewerHandler.status = status
    ViewerHandler.token = token
    ViewerHandler.shutdown_event = shutdown_event

    server = ThreadingHTTPServer(("127.0.0.1", args.port), ViewerHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="pdd-viewer-http", daemon=True).start()

    bridge = None
    if not args.no_bridge:
        bridge = PddChatBridge(account, buffer, status, headless=args.headless)
        bridge.start()

    url = f"http://127.0.0.1:{args.port}/?token={token}"
    if not args.no_open:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    print("=" * 68)
    print("拼多多客服对话实时查看器已启动")
    if account:
        print(f"账号: {shop_name or '-'} ({account_key})")
    print(f"打开: {url}")
    if bridge and not args.headless:
        print("提示: 若弹出的浏览器显示登录页，请手动登录一次，会话会被持久化。")
    print("按 Ctrl+C 停止")
    print("=" * 68)

    try:
        while not shutdown_event.wait(1.0):
            pass
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        if bridge:
            bridge.stop()
            # 等 async_playwright 退出，浏览器窗口才会一起关闭
            bridge.join(timeout=8)
        server.shutdown()


if __name__ == "__main__":
    main()
