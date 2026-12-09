#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
飞鸽网页版浏览器桥（抖音方案A传输层）
=====================================
通过 Playwright 驱动本机 Edge（持久 profile 保登录）常驻抖店飞鸽客服工作台：
  - 接收：轮询会话列表 + 聊天区 DOM，提取买家新消息 -> 事件队列
  - 发送：切换到对应会话 -> 输入框填文本 -> 点发送按钮
  - 登录：复用 tools/reverse_probe/douyin/profile_v2 的登录态（首次扫码后长期有效）

线程模型：
  Playwright 同步 API 非线程安全，所有页面操作都在独立 worker 线程内完成。
  对外通过线程安全队列通信：
    - 事件队列（收到买家消息 -> 供 channel 消费）
    - 命令队列（send_text 等 -> 交给 worker 执行）

用法（独立自测）：
  python feige_bridge.py --self-test      # 打开飞鸽，扫描会话，向当前会话发一条测试消息

接入：
  channel（async）:
    bridge = FeigeBridge.instance()
    bridge.start()
    event = await asyncio.to_thread(bridge.get_event, timeout=3.0)
    bridge.send_text(buyer_name, reply)   # 阻塞到发送完成/超时
"""
import os
import sys
import time
import json
import queue
import logging
import threading
import concurrent.futures

# 路径常量（相对项目根）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

FEIGE_PROFILE = os.path.join(
    _PROJECT_ROOT, "tools", "reverse_probe", "douyin", "profile_v2"
)
WORKSPACE_URL = "https://im.jinritemai.com/pc_seller_v2/main/workspace"

_EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def _find_edge():
    for c in _EDGE_CANDIDATES:
        if os.path.exists(c):
            return c
    return None


def _is_valid_conv_title(title) -> bool:
    """判断一个 [title] 值是否可能是买家会话名。

    未读角标同样是 [title]（如 title="1"），且 DOM 序排在会话名之前。
    放行它会在 receive_cycle 里产生幽灵会话：程序「切到会话 1」，
    聊天区其实还是原来那位买家，同一条消息就被按两个会话名各读一遍、
    各回一遍（现场日志 `切换到有未读的会话: 1` + 同一句话回两遍）。
    """
    value = (title or "").strip()
    if not value or len(value) > 40:
        return False
    # 纯数字是未读角标/页码之类 UI 元素，不是买家会话
    if value.isdigit():
        return False
    # 买家名一般不含换行；带换行的多是多行 UI 文案
    if "\n" in value:
        return False
    return True


# 落盘状态最多保留多久：超过这个时间的快照说明程序很久没跑，
# 期间的历史消息不该因为「没见过」就重新回复一遍。
STATE_MAX_AGE_SECONDS = 24 * 3600


def default_state_path():
    """渲染快照的落盘路径（temp 目录，跨进程重启保留）。"""
    try:
        from utils.runtime_path import ensure_temp_dir

        return ensure_temp_dir("bridge") / "feige_seen_state.json"
    except Exception:
        return None


def _logger():
    lg = logging.getLogger("FeigeBridge")
    if not lg.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s [FeigeBridge] %(levelname)s %(message)s"))
        lg.addHandler(h)
        # 同时转发到 Loguru，使桥日志进入 app.log 与 UI「日志管理」页面，
        # 便于排查「是否读到买家消息」「为何未回复」等问题。
        try:
            from utils.logger_loguru import app_logger

            class _LoguruForwarder(logging.Handler):
                def emit(self, record):
                    try:
                        app_logger.log(record.levelno, record.getMessage())
                    except Exception:
                        pass

            lg.addHandler(_LoguruForwarder())
        except ImportError:
            pass
        lg.setLevel(logging.INFO)
    return lg


# ---------------- 注入页面的 JS ----------------
JS_LIST_CONVS = """
() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  // 未读角标也是 [title]（title="1"），且在 DOM 序中排在会话名之前。
  // 直接取第一个 [title] 会拿到角标，程序随后「切到会话 1」并重复读同一段
  // 聊天记录（现场日志：切换到有未读的会话: 1 -> 同一句话回两遍）。
  const pickTitle = (root) => {
    for (const t of root.querySelectorAll('[title]')) {
      const v = norm(t.getAttribute('title'));
      if (!v || v.length > 40 || /^\\d+$/.test(v)) continue;
      return v;
    }
    return '';
  };
  const out = [];
  const seen = new Set();
  // 未读数解析：飞鸽的未读有两种呈现——数字角标（"2"）和纯红点（无数字）。
  // 纯红点同样表示"买家在等"，必须算作 unread>0，否则首次运行时会把
  // 正在等回复的会话整段当历史吞掉。另外列表项文本里的「1分19秒」
  // 「136秒后超时」是平台的等待计时，也说明买家在等。
  const readUnread = (root, text) => {
    let unread = 0;
    for (const b of root.querySelectorAll('.auxo-badge')) {
      const m = norm(b.textContent).match(/\\d+/);
      if (m) unread = Math.max(unread, parseInt(m[0], 10));
      else if (norm(b.textContent) === '') unread = Math.max(unread, 1); // 纯红点
    }
    if (!unread && /\\d+\\s*秒钟?后超时|\\d+\\s*秒钟待回复/.test(text)) unread = 1;
    return unread;
  };
  // 优先按新版会话项容器解析：裸 div[title] 会把校验提示/下拉框误当成会话
  // （曾出现幽灵会话「手机号码不能为空」），qa-conversation-chat-item 才是会话项。
  for (const el of document.querySelectorAll('[data-qa-id="qa-conversation-chat-item"]')) {
    const t = pickTitle(el);
    if (!t || seen.has(t)) continue;
    seen.add(t);
    const text = norm(el.textContent);
    out.push({title: t, unread: readUnread(el, text), preview: text.slice(0, 60)});
  }
  if (out.length) return out;
  // 回退：旧结构 div[title]
  for (const el of document.querySelectorAll('div[title]')) {
    const t = norm(el.getAttribute('title'));
    if (!t || t.length > 20 || seen.has(t)) continue;
    // 买家名一般不含空格/换行；UI 标题一般含空格或更长
    if (/\\s/.test(t)) continue;
    // 纯数字 title 是未读角标/页码之类 UI 元素，不是买家会话；
    // 误判会产生幽灵会话（如 title="1"），回复时又找不到而报错
    if (/^\\d+$/.test(t)) continue;
    let unread = 0;
    // 统计该列表项内未读角标数字
    const b = el.querySelector('.auxo-badge sup, .auxo-badge');
    if (b) {
      const m = (b.textContent || '').match(/\\d+/);
      if (m) unread = parseInt(m[0], 10);
    }
    const preview = (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
    seen.add(t);
    out.push({title: t, unread: unread, preview: preview});
  }
  return out;
}
"""

JS_READ_CHAT = """
() => {
  const out = [];
  for (const el of document.querySelectorAll('[class*="messageNotMe"],[class*="messageMe"]')) {
    const cls = el.className || '';
    const pre = el.querySelector('pre');
    const span = el.querySelector('span');
    let text = (pre ? pre.textContent : (span ? span.textContent : el.textContent)) || '';
    text = text.trim();
    if (!text) continue;
    const isMe = cls.indexOf('messageMe') >= 0;
    const notMe = cls.indexOf('messageNotMe') >= 0;
    out.push({from: isMe ? 'me' : (notMe ? 'buyer' : 'unknown'), text: text});
  }
  return out;
}
"""

JS_ACTIVE_TITLE = """
() => {
  // 1) 左栏活动会话项（data-btm-id 含 current）内的 [title]
  // 注意：未读角标也是 [title]（如 title="1"）且在 DOM 序中靠前，
  // 必须按与 JS_LIST_CONVS 相同的规则过滤，否则会得到幽灵会话名。
  const cur = [...document.querySelectorAll('[data-btm-id*="current"]')];
  for (const el of cur) {
    if (!el.querySelectorAll) continue;
    for (const t of el.querySelectorAll('[title]')) {
      const v = (t.getAttribute('title') || '').trim();
      if (v && v.length <= 40 && !/\\s/.test(v) && !/^\\d+$/.test(v)) return v;
    }
  }
  // 2) 兜底：输入框 placeholder "发送给 X，..."
  const ta = document.querySelector('textarea');
  if (ta && ta.placeholder) {
    const m = ta.placeholder.match(/发送给\\s*(.+?)[，,]/);
    if (m) return m[1].trim();
  }
  return null;
}
"""

JS_CLICK_CONV = """
(name) => {
  // 会话项的 [title] 里，未读角标（title="1"）排在会话名之前，
  // 直接取第一个 [title] 会把点击目标认成角标数字。
  const pickTitle = (root) => {
    for (const t of root.querySelectorAll('[title]')) {
      const v = (t.getAttribute('title') || '').trim();
      if (!v || v.length > 40 || /^\\d+$/.test(v)) continue;
      return v;
    }
    return '';
  };
  // 优先点击新版会话项容器（点击内层 title 节点不一定能触发选中）
  for (const item of document.querySelectorAll('[data-qa-id="qa-conversation-chat-item"]')) {
    if (pickTitle(item) === name) { item.click(); return true; }
  }
  const el = [...document.querySelectorAll('div[title]')].find(e => (e.getAttribute('title') || '').trim() === name);
  if (el) { el.click(); return true; }
  return false;
}
"""

JS_FILL_AND_SEND = """
() => {
  const ta = document.querySelector('textarea');
  return !!ta;
}
"""

JS_PAGE_STATE = """
() => {
  const ta = document.querySelector('textarea');
  const url = location.href;
  const title = document.title || '';
  const bodyText = (document.body ? document.body.innerText : '').slice(0, 300);
  // 注意：不能用宽泛的「登录/短信/手机号」匹配——工作台公告里出现
  // 「工单短信下线」等字样会把已登录页面误判为登录页，导致桥永不就绪
  const hasLoginHint = /扫码登录|请登录|手机号登录|登录后查看|二维码登录/.test(bodyText)
    || /\\/login/i.test(url);
  const hasConvItem = !!document.querySelector('[data-qa-id="qa-conversation-chat-item"]');
  return {
    url: url, title: title, hasInput: !!ta, hasConvItem: hasConvItem,
    placeholder: ta ? (ta.placeholder || '') : '',
    hasLoginHint: hasLoginHint, body: bodyText
  };
}
"""


class FeigeBridge:
    """飞鸽浏览器桥单例。"""

    _instance = None
    _lock = threading.Lock()

    @classmethod
    def instance(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = FeigeBridge()
            return cls._instance

    def __init__(self):
        self.log = _logger()
        self._stop = threading.Event()
        self._thread = None
        self._page = None
        self._ctx = None
        self._ready = threading.Event()
        self._event_q = queue.Queue()
        self._cmd_q = queue.Queue()
        self._seen = {}          # title -> [(from, text)] 最近一次渲染快照（按顺序）
        self._active_title = None
        self._pending_prime = False  # 预热因列表未加载被延后时置位
        self._cycles = 0             # 轮询周期计数（心跳日志用）
        self._empty_cycles = 0       # 连续「找不到工作台 UI」的周期数（自愈用）
        self._last_recover_ts = 0.0  # 上次自愈时间，避免频繁重开页面
        self._last_stats = {}        # 最近一次轮询概况（心跳日志用）
        # 上次运行的渲染快照落盘位置：重启后据此判断「哪些是真新消息」，
        # 否则停服期间买家发的消息会被预热当成历史一并吞掉。
        self.state_path = default_state_path()
        self._state_loaded = False   # 是否已尝试从磁盘恢复快照
        self._restored_state = False  # 是否真的恢复出了上次运行的快照
        self._state_dirty = False    # 快照有变化、待落盘
        self._last_save_ts = 0.0
        self._prime_settle_seconds = 0.8  # 预热时等渲染稳定的单次间隔

    # ---------- 生命周期 ----------
    def start(self, headless=False):
        if self._thread and self._thread.is_alive():
            self.log.warning("bridge already running")
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._worker, args=(headless,), daemon=True, name="feige-bridge"
        )
        self._thread.start()
        self._ready.wait(timeout=120)
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        # 停服前把快照落盘，下次启动才分得清「停服期间的新消息」和「历史」
        self._save_state(force=True)

    @property
    def is_ready(self):
        return self._ready.is_set() and not self._stop.is_set()

    # ---------- 快照持久化 ----------
    def _save_state(self, force=False):
        """把当前渲染快照写入磁盘，供下次启动判断新消息。

        只在快照有变化时落盘，且最多每 5 秒一次，避免每轮轮询都写文件。
        """
        if self.state_path is None:
            return
        # 空快照不写盘：它不含任何信息，却会把上次运行留下的有效快照覆盖掉
        # （例如启动后未登录就退出），下次启动就只能退回"首次运行"了。
        if not self._seen:
            return
        if not force and not self._state_dirty:
            return
        if not force and time.time() - self._last_save_ts < 5.0:
            return
        payload = {
            "saved_at": time.time(),
            "seen": {k: [list(item) for item in v] for k, v in self._seen.items()},
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            # 原子替换：中途崩溃也不会留下半个文件
            os.replace(tmp, self.state_path)
            self._state_dirty = False
            self._last_save_ts = time.time()
        except Exception as e:
            self.log.warning("快照落盘失败: %s", repr(e))

    def _load_state(self):
        """从磁盘恢复上次运行的渲染快照。

        恢复失败/文件缺失/内容过期都按「首次运行」处理（self._seen 保持空），
        由 _prime_seen 走保守路径。绝不能让加载失败阻断启动。
        """
        if self._state_loaded:
            return
        self._state_loaded = True
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as e:
            self.log.warning("快照读取失败，按首次运行处理: %s", repr(e))
            return
        if not isinstance(payload, dict):
            return
        saved_at = float(payload.get("saved_at") or 0)
        if time.time() - saved_at > STATE_MAX_AGE_SECONDS:
            self.log.info(
                "上次快照已过期（%.1f 小时前），按首次运行处理",
                (time.time() - saved_at) / 3600.0,
            )
            return
        raw = payload.get("seen") or {}
        if not isinstance(raw, dict):
            return
        restored = {}
        for title, items in raw.items():
            if not isinstance(title, str) or not isinstance(items, list):
                continue
            pairs = []
            for item in items:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    pairs.append((str(item[0]), str(item[1])))
            if pairs:
                restored[title] = pairs
        if restored:
            self._seen = restored
            self._restored_state = True
            self.log.info(
                "已恢复上次运行的聊天快照: %d 个会话（据此判断重启期间的新消息）",
                len(restored),
            )

    # ---------- 对外事件/命令 ----------
    def get_event(self, timeout=1.0):
        """取一条事件；超时返回 None。事件: {kind, session, content, msg_id, ts}"""
        try:
            return self._event_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def send_text(self, session, text, timeout=60):
        """发送文本消息到指定买家会话（阻塞到完成）。返回 True/False。"""
        fut = concurrent.futures.Future()
        self._cmd_q.put(("send_text", (session, text), fut))
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            self.log.error("send_text 超时")
            return False

    # ---------- worker ----------
    def _worker(self, headless):
        try:
            from playwright.sync_api import sync_playwright

            edge = _find_edge()
            self.log.info("启动飞鸽桥浏览器: %s", edge)
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    FEIGE_PROFILE,
                    executable_path=edge,
                    headless=headless,
                    args=["--disable-blink-features=AutomationControlled", "--disable-notifications"],
                )
                self._ctx = ctx
                pages = list(ctx.pages)
                page = None
                # 持久 profile 会恢复上次的多个标签页，优先复用已在工作台的标签，
                # 避免把无关标签页当成收发页面
                for pg in pages:
                    try:
                        if "workspace" in (pg.url or ""):
                            page = pg
                            break
                    except Exception:
                        continue
                if page is None:
                    page = pages[0] if pages else ctx.new_page()
                self._page = page
                try:
                    page.goto(WORKSPACE_URL, wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    self.log.warning("goto 异常: %s", repr(e))
                # 等待工作台就绪（已登录；有无打开的具体会话都算就绪）
                ok = self._wait_ready(page, timeout=90)
                if ok:
                    self.log.info("飞鸽工作台就绪（已登录）")
                    self._ready.set()
                else:
                    self.log.error("未进入飞鸽工作台（可能未登录或页面异常），请检查浏览器窗口")
                    self._ready.set()  # 仍然标记 ready，让上层知道已启动但可能未登录
                # 预热：先恢复上次运行的快照，再按增量决定哪些是重启期间的新消息。
                # 绝不能无条件把当前屏幕上的气泡全标成已见——启动窗口实测
                # 8~264 秒，买家在这期间发的消息会和历史一起被吞掉，
                # 表现就是「重启后第一条消息总是不回复」。
                try:
                    self._load_state()
                    self._prime_seen(page)
                except Exception as e:
                    self.log.warning("预热失败: %s", repr(e))
                self._poll_loop(page)
        except Exception as e:
            self.log.error("worker 异常退出: %s", repr(e))
        finally:
            self._ready.set()

    def _wait_ready(self, page, timeout=90):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._stop.is_set():
                return False
            try:
                st = page.evaluate(JS_PAGE_STATE)
            except Exception:
                st = None
            if st:
                url = st.get("url", "") or ""
                # 必须真的看到会话项或「发送给 X」输入框，才算工作台就绪；
                # 仅凭 URL + 任意 textarea 会把中间的加载页/跳转页误判为就绪
                if "workspace" in url and not st.get("hasLoginHint"):
                    if st.get("hasConvItem") or "发送给" in (st.get("placeholder") or ""):
                        return True
            time.sleep(2)
        return False

    def _poll_loop(self, page):
        while not self._stop.is_set():
            # 1. 先处理外部命令（发送等）
            self._drain_commands(page)
            # 2. 扫描新买家消息
            try:
                self._receive_cycle(page)
            except Exception as e:
                self.log.error("receive_cycle 异常: %s", repr(e))
            # 3. 快照落盘：程序被强杀/断电时也不会丢掉「已经处理到哪」，
            #    下次启动照样能分出重启期间的新消息（有变化才写，最多 5 秒一次）
            self._save_state()
            # 3. 心跳日志：没有日志的「静默失效」最难排查，定期输出轮询概况
            self._cycles += 1
            if self._cycles % 30 == 0:
                st = self._last_stats or {}
                self.log.info(
                    "桥心跳: 会话数=%s 活动会话=%s 买家气泡=%s 空转周期=%s url=%s",
                    st.get("convs"), st.get("active"), st.get("buyer_msgs"),
                    self._empty_cycles, (st.get("url") or "")[:60],
                )
            time.sleep(2.0)

    def _maybe_recover(self, page):
        """页面已不在飞鸽聊天 UI 时自愈：重新打开工作台并重新预热。"""
        now = time.time()
        if self._empty_cycles < 5 or now - self._last_recover_ts < 60:
            return
        self._last_recover_ts = now
        self.log.warning(
            "连续 %d 个周期未检测到飞鸽会话 UI，尝试重新打开工作台", self._empty_cycles
        )
        try:
            page.goto(WORKSPACE_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log.warning("重新打开工作台失败: %s", repr(e))
            self._empty_cycles = 0
            return
        if self._wait_ready(page, timeout=45):
            self.log.info("飞鸽工作台已重新就绪，重新预热历史消息（自愈期间到达的消息可能被跳过）")
            try:
                self._prime_seen(page)
            except Exception as e:
                self.log.warning("自愈后预热失败: %s", repr(e))
        else:
            self.log.error("重新打开后仍未就绪，请检查飞鸽窗口是否停留在登录页")
        self._empty_cycles = 0

    def scan_convs(self, timeout=30):
        """扫描会话列表（在工作线程内执行）。返回 [{title, unread, preview}]。"""
        fut = concurrent.futures.Future()
        self._cmd_q.put(("scan_convs", (), fut))
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return []

    def read_chat(self, session, timeout=30):
        """读指定会话聊天区（工作线程内执行）。返回 [{from, text}, ...]。"""
        fut = concurrent.futures.Future()
        self._cmd_q.put(("read_chat", (session,), fut))
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return None

    def get_state(self, timeout=30):
        """读取页面登录态（工作线程内执行）。返回 {url, title, hasInput, hasLoginHint, body}。"""
        fut = concurrent.futures.Future()
        self._cmd_q.put(("get_state", (), fut))
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return None

    def js_eval(self, expr, timeout=30):
        """在工作线程内执行任意 JS 表达式（诊断/调试用）。返回求值结果。"""
        fut = concurrent.futures.Future()
        self._cmd_q.put(("js_eval", (expr,), fut))
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return None

    def _drain_commands(self, page):
        for _ in range(50):
            if self._stop.is_set():
                return
            try:
                cmd, args, fut = self._cmd_q.get_nowait()
            except queue.Empty:
                return
            try:
                if cmd == "send_text":
                    ok = self._do_send_text(page, *args)
                    fut.set_result(ok)
                elif cmd == "scan_convs":
                    fut.set_result(page.evaluate(JS_LIST_CONVS))
                elif cmd == "read_chat":
                    session = args[0]
                    page.evaluate(JS_CLICK_CONV, session)
                    time.sleep(1.0)
                    fut.set_result(page.evaluate(JS_READ_CHAT))
                elif cmd == "get_state":
                    fut.set_result(page.evaluate(JS_PAGE_STATE))
                elif cmd == "js_eval":
                    expr = args[0]
                    if isinstance(expr, str):
                        fut.set_result(page.evaluate(expr))
                    else:
                        fut.set_result(page.evaluate(expr))
                else:
                    fut.set_result(False)
            except Exception as e:
                self.log.error("命令 %s 执行异常: %s", cmd, repr(e))
                fut.set_result(False)

    # ---------- 接收 ----------
    def _prime_seen(self, page, convs=None):
        """启动预热：把当前可见的买家消息全部标记为已见（不产生事件）。

        去重改为保存「渲染快照 + 序列重叠比对」，不再用文本出现次数：
        飞鸽聊天区是虚拟列表，新消息进入、旧消息滚出时同名文本的计数不变，
        按计数去重会把买家连发的重复消息（如两条「你好」）吞掉。
        """
        # 幂等：确保上次运行的快照已恢复。预热是决定「哪些算历史」的唯一
        # 时机，快照没加载就等于首次运行，重启期间的消息会被一并吞掉。
        self._load_state()
        # 工作台首屏为异步渲染，刚就绪时列表可能还是空的；
        # 若不等待就预热，历史消息会在首个轮询周期被当成新消息刷屏回复。
        convs = list(convs) if convs else []
        if not convs:
            for _ in range(15):
                try:
                    convs = page.evaluate(JS_LIST_CONVS)
                except Exception as e:
                    self.log.debug("预热读会话列表异常: %s", repr(e))
                if convs:
                    break
                time.sleep(1.0)
        if not convs:
            # 列表超时仍为空：延后到首个能看到会话的轮询周期再预热
            self._pending_prime = True
            self.log.warning("预热暂未发现会话（列表未加载或确无会话），延后到轮询中预热")
            return
        for c in convs:
            if not _is_valid_conv_title(c.get("title")):
                continue
            try:
                clicked = page.evaluate(JS_CLICK_CONV, c["title"])
            except Exception as e:
                self.log.warning("预热点击会话 %s 失败: %s", c["title"], repr(e))
                continue
            if not clicked:
                # 没切过去就读聊天区，读到的是上一个会话的内容，会被错误归属
                self.log.warning("预热点击会话失败（未找到），跳过: %s", c["title"])
                continue
            # 等聊天区渲染稳定再读取：飞鸽历史消息是分批懒加载的，
            # 首次非空时往往只渲染了尾部几条；若就此标记，几秒后
            # 列表补全，旧消息会被轮询当成新消息触发回复（刷屏）。
            msgs = []
            prev_len = -1
            for _ in range(6):
                time.sleep(self._prime_settle_seconds)
                try:
                    msgs = page.evaluate(JS_READ_CHAT) or []
                except Exception:
                    msgs = []
                if msgs and len(msgs) == prev_len:
                    break
                prev_len = len(msgs)
            cur = [(m["from"], m["text"]) for m in msgs]
            if not cur:
                continue
            # 已有快照（上次运行留下的）时走增量比对：停服期间买家发的新消息
            # 会出现在这里的 cur 里，必须照常回复，不能当历史吞掉。
            # 只有从未运行过（快照为空）时才走「全部按历史处理」的保守路径。
            prev = self._seen.get(c["title"])
            if prev:
                new_items = self._diff_snapshot(prev, cur, c["title"])
                self._seen[c["title"]] = cur
                emitted = self._emit_items(c["title"], new_items)
                self.log.info(
                    "预热会话 %s: 沿用上次快照，历史 %d 条，重启期间新增 %d 条买家消息"
                    "（已派发 %d 条）",
                    c["title"], sum(1 for f, _ in cur if f == "buyer"),
                    sum(1 for f, _ in new_items if f == "buyer"), emitted,
                )
            elif self._restored_state:
                # 恢复了上次快照，但这是快照里没有的**新会话**：说明买家在
                # 停服/启动窗口里新开了一个会话。整段都是新消息，照常回复；
                # 只在首次运行（完全没有历史参照）时才走下面的保守路径。
                self._seen[c["title"]] = cur
                emitted = self._emit_items(c["title"], cur)
                self.log.info(
                    "预热会话 %s: 快照中无此会话（重启期间新开），派发 %d 条买家消息",
                    c["title"], emitted,
                )
            else:
                self._seen[c["title"]] = cur
                # 首次运行（无历史参照）不能一律当历史：会话列表的未读角标
                # 说明买家此刻就在等回复。此时至少补最后一条买家消息，
                # 否则买家刚发的求助会被整段历史一起吞掉（现场：重启后
                # 买家发「你好」，日志只有"已标记 3 条历史消息"，再无下文）。
                waiting = int(c.get("unread") or 0) > 0
                buyer_items = [item for item in cur if item[0] == "buyer"]
                new_items = buyer_items[-1:] if (waiting and buyer_items) else []
                emitted = self._emit_items(c["title"], new_items)
                self.log.info(
                    "预热会话 %s: 首次运行，已标记 %d 条历史消息%s",
                    c["title"], sum(1 for f, _ in cur if f == "buyer"),
                    "；有未读（买家在等），补派发最后 1 条" if emitted else "",
                )
        self._state_dirty = True
        self._save_state(force=True)

    def _receive_cycle(self, page):
        try:
            url = page.url or ""
        except Exception:
            url = ""
        convs = page.evaluate(JS_LIST_CONVS)
        self._last_stats = {
            "url": url, "convs": len(convs or []), "active": None, "buyer_msgs": 0,
        }
        if not convs:
            # 区分两种情况：页面还在工作台/聊天 UI 只是暂无会话（正常），
            # 与页面已跳走/白屏（需要自愈）
            try:
                st = page.evaluate(JS_PAGE_STATE) or {}
            except Exception:
                st = {}
            on_workspace = "workspace" in (st.get("url") or "")
            if not on_workspace or not st.get("hasInput"):
                self._empty_cycles += 1
                self._maybe_recover(page)
            else:
                self._empty_cycles = 0
            return
        # 预热被延后过：首次看到会话列表时先补做预热，本周期不产生事件
        if self._pending_prime:
            self._pending_prime = False
            self.log.info("轮询中补做历史消息预热")
            self._prime_seen(page, convs=convs)
            return
        # 活动会话
        try:
            self._active_title = page.evaluate(JS_ACTIVE_TITLE)
        except Exception:
            self._active_title = None
        if not _is_valid_conv_title(self._active_title):
            self._active_title = None
        self._last_stats["active"] = self._active_title
        convs = [c for c in convs if _is_valid_conv_title(c.get("title"))]
        # 一个周期内同一会话只读一次：切过去读一遍、再按「活动会话」读一遍，
        # 读的是同一块聊天区，第二遍拿到的增量只会是这两次读取之间渲染出来的
        # 内容，白白多一轮 AI 调用（也是「同一句话回两遍」的成因之一）。
        read_titles = set()
        # 优先切到有未读的会话（跳过正在处理的）
        for c in convs:
            if c["unread"] > 0 and c["title"] != self._active_title:
                self.log.info("切换到有未读的会话: %s", c["title"])
                try:
                    clicked = page.evaluate(JS_CLICK_CONV, c["title"])
                except Exception as e:
                    self.log.warning("点击会话 %s 异常: %s", c["title"], repr(e))
                    continue
                if not clicked:
                    # 点击失败时聊天区仍是别的会话，按此名字读取会张冠李戴
                    self.log.warning("点击会话失败，跳过: %s", c["title"])
                    continue
                time.sleep(1.0)
                read_titles.add(c["title"])
                self._read_and_emit(page, c["title"])
        # 读当前活动会话：标题必须能对上可见会话列表，防止
        # 角标等 UI 元素产生的幽灵标题把聊天区内容错误归属
        conv_titles = {c["title"] for c in convs if c.get("title")}
        if self._active_title and self._active_title in conv_titles \
                and self._active_title not in read_titles:
            self._read_and_emit(page, self._active_title)
        self._empty_cycles = 0

    def _read_and_emit(self, page, title):
        try:
            msgs = page.evaluate(JS_READ_CHAT)
        except Exception as e:
            self.log.error("读聊天区异常: %s", repr(e))
            return
        prev = self._seen.get(title)
        cur = [(m["from"], m["text"]) for m in msgs]
        self._last_stats["buyer_msgs"] = sum(1 for f, _ in cur if f == "buyer")
        if not cur:
            # 渲染空转（切会话瞬间、懒加载还没填充）不能覆盖已有快照：
            # 一旦把快照写成 []，下一个周期整段历史都会被当成新消息刷一遍。
            self.log.debug("会话 %s 本次读到空聊天区，保留原快照", title)
            return
        if prev is None:
            # 首次出现的新会话：只回应最后一条买家消息，避免把历史记录整段刷一遍
            self._seen[title] = cur
            self._state_dirty = True
            buyer_items = [item for item in cur if item[0] == "buyer"]
            new_items = buyer_items[-1:]
        else:
            new_items = self._diff_snapshot(prev, cur, title)
            if cur != prev:
                self._state_dirty = True
            self._seen[title] = cur
        self._emit_items(title, new_items)

    def _emit_items(self, title, new_items):
        """把新气泡转成事件入队，返回真正派发的买家消息条数。"""
        emitted = 0
        for offset, (who, text) in enumerate(new_items):
            if who != "buyer":
                continue
            ev = {
                "kind": "buyer_msg",
                "session": title,
                "content": text,
                "msg_id": "dy_%s_%s" % (
                    title, abs(hash((title, text, offset, int(time.time())))) % 10**10
                ),
                "ts": int(time.time()),
            }
            self.log.info("新买家消息 [%s]: %s", title, text)
            self._event_q.put(ev)
            emitted += 1
        return emitted

    def _diff_snapshot(self, prev, cur, title):
        """算出 cur 相对 prev 真正新增的气泡。

        飞鸽聊天区是虚拟列表，同一个会话的渲染快照会以四种方式变化：
          A) 正常追加 / 顶部旧气泡滚出：prev 的一段后缀就是 cur 的开头；
          B) 更早的历史被懒加载补进来：cur 以 prev 结尾（纯重渲染，无新消息）；
          C) 补进更早历史且有新消息：cur = 更早历史 + prev + 新消息；
          D) 整块重载（回会话 / 页面刷新）：cur 与 prev 毫无共同内容。

        原来只做 A 一种重叠匹配，遇到 B/C 时重叠为 0，把整段历史当成新消息：
        现场就是买家什么都没发，桥在一个周期里连报 6 条历史「新买家消息」，
        AI 于是把已经回过的内容原样又回了一遍。

        四种情况都不产出事件之外的情况一律不派发：宁可漏掉一条极端情况下的
        真新消息，也不能拿历史去刷买家的屏。
        """
        if not cur:
            return []
        if not prev:
            return cur

        # A) 后缀/前缀重叠：追加与顶部滚出都走这条（也保住「连发两条相同文本」）
        limit = min(len(prev), len(cur))
        overlap = 0
        for size in range(limit, 0, -1):
            if prev[len(prev) - size:] == cur[:size]:
                overlap = size
                break
        if overlap:
            return cur[overlap:]

        # B) cur 完整地以 prev 结尾：历史补全/重渲染，没有新消息
        if len(cur) >= len(prev) and cur[len(cur) - len(prev):] == prev:
            self.log.debug(
                "会话 %s 重渲染（补进 %d 条更早历史），无新消息",
                title, len(cur) - len(prev),
            )
            return []

        # C) prev 作为整块出现在 cur 中间，其后的内容才是新增
        for size in range(min(len(prev), 8), 0, -1):
            anchor = prev[:size]
            for i in range(len(cur) - size, -1, -1):
                if cur[i:i + size] != anchor:
                    continue
                if cur[i:i + len(prev)] == prev:
                    return cur[i + len(prev):]
        # D) 整块重载：没有可信锚点，本周期不回复
        self.log.warning(
            "会话 %s 聊天区整块重载（%d 条 -> %d 条），无共同锚点，本次不产生回复事件",
            title, len(prev), len(cur),
        )
        return []

    # ---------- 发送 ----------
    def _do_send_text(self, page, session, text):
        try:
            # 1. 切到目标会话
            ok = page.evaluate(JS_CLICK_CONV, session)
            if not ok:
                self.log.error("未找到会话: %s", session)
                return False
            time.sleep(1.2)
            # 2. 确认输入框 placeholder 指向该买家（防止切错）
            ph = ""
            try:
                ph = page.evaluate("() => (document.querySelector('textarea')||{}).placeholder || ''")
            except Exception:
                pass
            if session not in ph:
                self.log.warning("输入框指向可能不符 (ph=%s, want=%s)，重试一次", ph, session)
                page.evaluate(JS_CLICK_CONV, session)
                time.sleep(1.2)
            # 3. 填文本 + 发送
            ta = page.locator("textarea")
            ta.fill(str(text))
            time.sleep(0.3)
            btn = page.locator('[data-qa-id="qa-send-message-button"]')
            if btn.count() > 0:
                btn.first.click()
            else:
                ta.press("Enter")
            time.sleep(1.0)
            self.log.info("已发送 -> [%s]: %s", session, text)
            return True
        except Exception as e:
            self.log.error("发送失败: %s", repr(e))
            return False


def self_test():
    bridge = FeigeBridge.instance()
    bridge.start()
    if not bridge._ready.wait(timeout=120):
        print("[FAIL] 桥未就绪")
        return
    time.sleep(3)
    print("[OK] 桥已就绪")
    convs = bridge.scan_convs()
    print("[会话列表]", json.dumps(convs, ensure_ascii=False))
    if convs:
        target = convs[0]["title"]
        print("[发送测试] -> %s" % target)
        ok = bridge.send_text(target, "[桥自测] 自动回复链路测试")
        print("[发送结果]", ok)
    bridge.stop()


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        bridge = FeigeBridge.instance()
        bridge.start()
        print("飞鸽桥已启动。按 Ctrl+C 停止。")
        try:
            while True:
                ev = bridge.get_event(timeout=1.0)
                if ev:
                    print("EVENT:", ev)
        except KeyboardInterrupt:
            bridge.stop()
            print("已停止")
