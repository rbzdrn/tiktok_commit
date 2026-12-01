"""定位抖音直播间输入框：把页面上所有像输入框的元素都列出来，再逐个试项目里的候选选择器。

只做定位，不发送。跑完把结果贴回来，再决定改哪个选择器。
"""

from __future__ import annotations

import json
import sys
import time

from danmaku_base import make_browser_options

try:
    from DrissionPage import ChromiumPage
except ImportError:
    print("装不上 DrissionPage，先跑 uv sync", file=sys.stderr)
    raise SystemExit(1)

ROOM = sys.argv[1] if len(sys.argv) > 1 else "https://live.douyin.com/130705998319"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9811

# 项目里给抖音配的候选（agent/sender.py:31-46）
CANDIDATES = [
    "css:[contenteditable='true']",
    "css:textarea",
    "css:[class*='webcast-chatroom___input']",
    "css:[data-e2e='chat-input']",
    "css:[class*='chat-input']",
    "css:[class*='comment-input']",
    "css:[class*='editor']",
    "css:[class*='input-area']",
]

JS_DUMP = r"""
const out = [];
function desc(el) {
  const cs = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return {
    tag: el.tagName.toLowerCase(),
    cls: (el.className || '').toString().slice(0, 160),
    id: el.id || '',
    placeholder: el.getAttribute('placeholder') || '',
    ce: el.getAttribute('contenteditable') || '',
    role: el.getAttribute('role') || '',
    data_e2e: el.getAttribute('data-e2e') || '',
    aria: el.getAttribute('aria-label') || '',
    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
    visible: !!(r.width && r.height && cs.visibility !== 'hidden' && cs.display !== 'none'),
  };
}

// 1. 所有 contenteditable / textarea / input
for (const el of document.querySelectorAll("[contenteditable], textarea, input[type='text'], input:not([type])")) {
  out.push(Object.assign({ kind: 'editable' }, desc(el)));
}

// 2. 所有 class 里带 chatroom / input / comment / editor 的，限制数量
const seen = new Set();
for (const el of document.querySelectorAll("[class*='chatroom'],[class*='chat-input'],[class*='comment-input'],[class*='editor'],[class*='input-area'],[class*='send']")) {
  if (seen.has(el)) continue;
  seen.add(el);
  const d = desc(el);
  if (!d.visible) continue;
  out.push(Object.assign({ kind: 'candidate' }, d));
}

return JSON.stringify({ url: location.href, title: document.title, items: out.slice(0, 80) });
"""


def main() -> int:
    co, browser = make_browser_options(headless=False, port=PORT)
    print(f"[probe] 启动 {browser}，端口 {PORT} …", flush=True)
    page = ChromiumPage(co)

    print(f"[probe] 打开 {ROOM}", flush=True)
    page.get(ROOM)
    time.sleep(10)          # 抖音直播间是懒加载的，聊天区要等一会

    # 点一下播放区，很多直播间不点不渲染交互区
    try:
        v = page.ele("css:video", timeout=3)
        if v:
            v.click()
            print("[probe] 已点击播放区", flush=True)
            time.sleep(3)
    except Exception as e:
        print(f"[probe] 点播放区失败：{type(e).__name__}: {e}", flush=True)

    raw = page.run_js(JS_DUMP)
    data = json.loads(raw) if isinstance(raw, str) else raw
    print(f"\n[probe] 页面标题：{data.get('title')!r}")
    print(f"[probe] 当前地址：{data.get('url')!r}\n")

    editables = [i for i in data["items"] if i["kind"] == "editable"]
    candidates = [i for i in data["items"] if i["kind"] == "candidate"]

    print(f"===== 可编辑元素（{len(editables)} 个）=====")
    for i, it in enumerate(editables):
        print(f"[{i}] <{it['tag']}> cls={it['cls']!r} ce={it['ce']!r} ph={it['placeholder']!r} "
              f"e2e={it['data_e2e']!r} rect={it['rect']} visible={it['visible']}")

    print(f"\n===== 相关容器（{len(candidates)} 个，只显示可见的）=====")
    for i, it in enumerate(candidates[:30]):
        print(f"[{i}] <{it['tag']}> cls={it['cls']!r} rect={it['rect']}")

    print("\n===== 逐个试项目里的候选选择器 =====")
    for sel in CANDIDATES:
        try:
            ele = page.ele(sel, timeout=0.8)
        except Exception as e:
            print(f"  {sel:<48} 异常 {type(e).__name__}")
            continue
        if not ele:
            print(f"  {sel:<48} 未命中")
            continue
        try:
            html = (ele.html or "")[:200].replace("\n", " ")
            rect = ele.rect.location if ele.rect else None
        except Exception:
            html, rect = "", None
        print(f"  {sel:<48} ✓ 命中  rect={rect}")
        print(f"      {html}")

    print("\n[probe] 浏览器保持打开 120 秒，你可以自己看一眼页面。Ctrl+C 结束。", flush=True)
    try:
        time.sleep(120)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
