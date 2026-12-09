"""拼多多浏览器桥（与抖音飞鸽桥同构）。

只保留「一个客户端」：用 Playwright 打开已登录的拼多多商家客服工作台，
直接监听页面自身建立的 WebSocket（wss://m-ws.pinduoduo.com/）接收买家消息；
回复仍走现有 HTTP 接口（无状态请求，不构成额外登录，不会与页面互踢）。

这样既能在原生后台界面里看对话，又不会出现「账户在别处登录」。
"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
from collections import deque

from Channel.pinduoduo.utils.ws_frame_decoder import DecodeError, decode_notification, extract_messages
from utils.logger_loguru import get_logger

CHAT_URL = "https://mms.pinduoduo.com/chat-merchant/index.html"
# 买家文本消息
BUYER_TEXT_TYPE = 0
COOKIE_SYNC_INTERVAL = 90.0

# 发送成功后把后台页面切到该买家会话，让回复在原生界面里可见。
# 匹配优先用买家昵称，昵称缺失时退回用回复文本（会话列表的最后一条预览）。
JS_FOCUS_CONV = """
({name, text}) => {
  const w = window.innerWidth, h = window.innerHeight;
  const collect = (needle) => {
    const out = [];
    const seen = new Set();
    if (!needle) return out;
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null);
    let node;
    while ((node = walker.nextNode())) {
      const t = (node.nodeValue || '').trim();
      if (!t || !t.includes(needle)) continue;
      const el = node.parentElement;
      if (!el || seen.has(el)) continue;
      seen.add(el);
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      // 只看左侧会话列表区域，排除右侧消息区和整块容器
      if (r.left > w * 0.55) continue;
      if (r.width > w * 0.45 || r.height > h * 0.3) continue;
      out.push({el, area: r.width * r.height, text: t.slice(0, 40)});
    }
    out.sort((a, b) => a.area - b.area);
    return out;
  };
  let cands = collect(name);
  let used = 'name';
  if (!cands.length && text) { cands = collect(text); used = 'text'; }
  if (!cands.length) {
    return {ok: false, used: 'none', left: (document.body.innerText || '').slice(0, 160)};
  }
  const c = cands[0];
  try { c.el.click(); } catch (e) {}
  return {ok: true, used, matched: c.text, cands: cands.length,
          cls: String(c.el.className || ''), tag: c.el.tagName};
}
"""

# 检查右侧消息区是否已经出现某段文本（用于判断点击是否真的把回复渲染出来）
JS_HAS_TEXT = """
(text) => {
  if (!text) return false;
  const w = window.innerWidth;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null);
  let node;
  while ((node = walker.nextNode())) {
    const t = (node.nodeValue || '');
    if (!t.includes(text)) continue;
    const el = node.parentElement;
    if (!el) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0 && r.left > w * 0.4) return true;
  }
  return false;
}
"""


class PddBridge:
    """进程内单例：常驻浏览器 + 事件队列。"""

    _instance: "PddBridge | None" = None
    _instance_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "PddBridge":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self.logger = get_logger("PddBridge")
        self._event_q: "queue.Queue[dict]" = queue.Queue()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen_ids: deque[str] = deque(maxlen=2000)
        self._seen_set: set[str] = set()
        self._lock = threading.RLock()
        self._closed = False
        # 发送成功后切换会话所需：页面句柄、桥事件循环、买家昵称、串行锁
        self._page = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._names: dict[str, str] = {}
        self._focus_lock: asyncio.Lock | None = None
        # 诊断计数：区分「没收到帧」和「收到帧但没解析出买家消息」
        self._stat = {
            "ws": 0,
            "text_frames": 0,
            "binary_frames": 0,
            "non_json": 0,
            "push": 0,
            "decoded": 0,
            "decode_error": 0,
            "buyer": 0,
            "last_preview": "",
        }

    # ---------------- 生命周期 ----------------

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set()

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, account: dict) -> None:
        if self.is_alive:
            return
        self._closed = False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main,
            args=(dict(account or {}),),
            name="pdd-bridge",
            daemon=True,
        )
        self._thread.start()

    def wait_ready(self, timeout: float = 120.0) -> bool:
        return self._ready.wait(timeout)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._ready.clear()
        if self._thread is not None:
            self._thread.join(timeout)

    def get_event(self, timeout: float = 2.0) -> dict | None:
        try:
            return self._event_q.get(timeout=timeout)
        except queue.Empty:
            return None

    # ---------------- 发送后同步界面 ----------------

    def focus_conversation(self, buyer_uid: str, reply_text: str = "") -> bool:
        """回复发送成功后，让后台页面切到该买家会话，使回复在原生界面可见。

        只在浏览器桥就绪时生效；任意线程可调用。
        """
        page = self._page
        loop = self._loop
        if page is None or loop is None or loop.is_closed() or not self._ready.is_set():
            return False
        uid = str(buyer_uid or "")
        if not uid:
            return False
        nickname = self._names.get(uid, "")
        if not nickname and not reply_text:
            return False
        try:
            asyncio.run_coroutine_threadsafe(
                self._focus_conversation_async(page, uid, nickname, reply_text), loop
            )
            return True
        except Exception as exc:
            self.logger.debug(
                f"调度会话切换失败: error_type={type(exc).__name__}"
            )
            return False

    async def _focus_conversation_async(
        self, page, buyer_uid: str, nickname: str, reply_text: str
    ) -> None:
        if self._focus_lock is None:
            return
        async with self._focus_lock:
            try:
                payload = {"name": nickname, "text": (reply_text or "")[:12]}
                result = await page.evaluate(JS_FOCUS_CONV, payload)
                self.logger.info(
                    f"会话切换: uid={buyer_uid} name={nickname!r} result={result}"
                )
                if isinstance(result, dict) and result.get("ok"):
                    await asyncio.sleep(1.2)
                    if not reply_text or await page.evaluate(JS_HAS_TEXT, reply_text[:24]):
                        return
                # 页面停在旧会话时点击不会重新拉取历史，重载后再点一次
                await page.reload(wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2.0)
                retry = await page.evaluate(JS_FOCUS_CONV, payload)
                self.logger.info(
                    f"会话切换(重载后): uid={buyer_uid} result={retry}"
                )
            except Exception as exc:
                self.logger.warning(
                    f"会话切换失败: uid={buyer_uid}, error_type={type(exc).__name__}, "
                    f"detail={str(exc)[:160]}"
                )

    # ---------------- 工作线程 ----------------

    def _thread_main(self, account: dict) -> None:
        try:
            asyncio.run(self._run(account))
        except Exception as exc:
            self.logger.warning(
                f"拼多多浏览器桥退出: error_type={type(exc).__name__}, detail={str(exc)[:200]}"
            )
        finally:
            self._ready.clear()
            self._closed = True

    async def _run(self, account: dict) -> None:
        from playwright.async_api import async_playwright

        from Channel.pinduoduo.pdd_login import PDDLogin

        shop_id = account.get("shop_id")
        user_id = account.get("user_id")
        profile_scope = f"pinduoduo:{shop_id}:{user_id}"
        login = PDDLogin(
            name=account.get("username") or "",
            password=account.get("password") or "",
            profile_scope=profile_scope,
        )

        async with async_playwright() as pw:
            user_data_dir = str(login._profile_dir(profile_scope))
            context = await login._launch_context(pw, user_data_dir, headless=False)
            context.on("page", self._attach_page)
            page = context.pages[0] if context.pages else await context.new_page()
            self._attach_page(page)
            # 供发送成功后的「切到该买家会话」使用
            self._page = page
            self._loop = asyncio.get_running_loop()
            self._focus_lock = asyncio.Lock()

            try:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=90000)
            except Exception:
                # 登录页或网络慢时保持窗口，由用户手动完成登录
                pass

            self.logger.info(f"拼多多商家后台已打开: {shop_id}-{user_id}")
            last_sync = 0.0
            last_stat = 0.0
            warned_login = False

            try:
                while not self._stop.is_set():
                    if page.is_closed():
                        self.logger.warning("拼多多后台窗口已关闭，浏览器桥退出")
                        break
                    try:
                        url = (page.url or "").lower()
                    except Exception:
                        url = ""
                    if "chat-merchant" in url:
                        if not self._ready.is_set():
                            self._ready.set()
                            self.logger.info(
                                f"拼多多客服工作台已就绪: {shop_id}-{user_id}"
                            )
                    elif "login" in url:
                        self._ready.clear()
                        if not warned_login:
                            warned_login = True
                            self.logger.warning(
                                "拼多多后台停留在登录页，请在弹出的浏览器中完成登录"
                            )
                    if self._ready.is_set():
                        now = time.time()
                        if now - last_sync >= COOKIE_SYNC_INTERVAL:
                            last_sync = now
                            await self._sync_cookies(context, account)
                        if now - last_stat >= 30:
                            last_stat = now
                            self.logger.info(
                                "桥诊断: ws={ws} text={text_frames} binary={binary_frames} "
                                "non_json={non_json} push={push} decoded={decoded} "
                                "decode_error={decode_error} buyer={buyer} preview={last_preview}".format(
                                    **self._stat
                                )
                            )
                    await asyncio.sleep(1.5)
            finally:
                self._page = None
                self._loop = None
                try:
                    await context.close()
                except Exception:
                    pass
                self.logger.info(f"拼多多商家后台已关闭: {shop_id}-{user_id}")

    async def _sync_cookies(self, context, account: dict) -> None:
        """把页面最新 cookie 同步到缓存/数据库，供 HTTP 发送使用。"""
        try:
            cookies = await context.cookies()
        except Exception:
            return
        raw: dict[str, str] = {}
        for item in cookies or []:
            domain = str(item.get("domain") or "")
            name = item.get("name")
            if "pinduoduo.com" in domain and name:
                raw[str(name)] = str(item.get("value") or "")
        if not raw:
            return
        shop_id = str(account.get("cookie_shop_id") or account.get("shop_id") or "")
        user_id = str(account.get("cookie_user_id") or account.get("user_id") or "")
        try:
            from Channel.pinduoduo.cookie_cache import cookie_cache
            from database import db_manager

            cookie_cache.set("pinduoduo", shop_id, user_id, raw)
            db_manager.update_account_cookies(
                "pinduoduo", shop_id, user_id, json.dumps(raw, ensure_ascii=False)
            )
        except Exception as e:
            self.logger.debug(
                f"同步 cookie 失败: error_type={type(e).__name__}"
            )

    # ---------------- 接收 ----------------

    def _attach_page(self, page) -> None:
        try:
            page.on("websocket", self._on_page_websocket)
        except Exception:
            return

    def _on_page_websocket(self, ws) -> None:
        try:
            self._stat["ws"] += 1
            self.logger.info(f"页面 WebSocket 已连接: {getattr(ws, 'url', '')}")
            ws.on("framereceived", self._on_ws_payload)
        except Exception:
            return

    def _on_ws_payload(self, payload) -> None:
        if isinstance(payload, (bytes, bytearray)):
            self._stat["binary_frames"] += 1
            self._handle_binary(bytes(payload))
            return
        text = str(payload or "")
        if not text.startswith("{"):
            self._stat["non_json"] += 1
            if not self._stat["last_preview"]:
                self._stat["last_preview"] = text[:80]
            return
        try:
            data = json.loads(text)
        except Exception:
            self._stat["non_json"] += 1
            return
        self._stat["text_frames"] += 1
        self._handle_push(data)

    def _handle_binary(self, raw: bytes) -> None:
        """二进制帧：按拼多多 titan 协议解出业务消息。"""
        try:
            notification = decode_notification(raw)
        except DecodeError as exc:
            self._stat["decode_error"] = self._stat.get("decode_error", 0) + 1
            if not self._stat["last_preview"]:
                self._stat["last_preview"] = f"decode_error:{str(exc)[:40]}"
            return
        if not notification:
            return
        self._stat["decoded"] = self._stat.get("decoded", 0) + 1
        for msg in extract_messages(notification):
            if msg.get("type") != BUYER_TEXT_TYPE:
                continue
            side = msg.get("from") or {}
            if not isinstance(side, dict) or side.get("role") != "user":
                continue
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            self._emit_buyer(
                buyer_uid=str(side.get("uid") or ""),
                nickname=str(msg.get("nickname") or ""),
                content=content,
                msg_id=str(msg.get("msg_id") or ""),
                ts=msg.get("ts") or time.time(),
            )

    def _handle_push(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        if data.get("response") == "push":
            self._stat["push"] += 1
            env = data.get("message")
            if isinstance(env, dict):
                self._stat["last_preview"] = (
                    f"push type={env.get('type')} from={(env.get('from') or {}).get('role')}"
                )
        if not isinstance(data, dict) or data.get("response") != "push":
            return
        envelope = data.get("message")
        if not isinstance(envelope, dict):
            return
        if envelope.get("type") != BUYER_TEXT_TYPE:
            return
        origin = (envelope.get("from") or {}).get("role")
        if origin != "user":
            return

        content = envelope.get("content")
        if not isinstance(content, str) or not content.strip():
            return

        buyer_uid = str((envelope.get("from") or {}).get("uid") or "")
        nickname = str(envelope.get("nickname") or "")
        msg_id = str(envelope.get("msg_id") or "")
        ts = envelope.get("ts") or envelope.get("time") or time.time()
        self._emit_buyer(buyer_uid, nickname, content, msg_id, ts)

    def _emit_buyer(
        self, buyer_uid: str, nickname: str, content: str, msg_id: str, ts
    ) -> None:
        if not buyer_uid or not content.strip():
            return
        dedupe_key = msg_id or f"{buyer_uid}:{content}:{ts}"
        with self._lock:
            if dedupe_key in self._seen_set:
                return
            self._seen_ids.append(dedupe_key)
            self._seen_set.add(dedupe_key)
            # deque 自动淘汰旧 key，集合超出窗口时按窗口重建
            if len(self._seen_set) > self._seen_ids.maxlen:
                self._seen_set = set(self._seen_ids)

        ev = {
            "kind": "buyer_msg",
            "session": buyer_uid,
            "nickname": nickname,
            "content": content,
            "msg_id": msg_id or dedupe_key,
            "ts": ts,
        }
        if nickname:
            # 记录 uid -> 昵称，发送后按昵称在页面会话列表中定位该买家
            self._names[buyer_uid] = nickname
        self._stat["buyer"] += 1
        self._stat["last_preview"] = f"buyer:{content[:30]}"
        self.logger.info(f"新买家消息 [{nickname or buyer_uid}]: {content[:60]}")
        self._event_q.put(ev)
