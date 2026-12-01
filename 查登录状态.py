"""确认抖音直播间为什么没有输入框：查登录状态。

抖音直播间的评论输入框只对已登录用户渲染。未登录时：
- 聊天列表照常显示（弹幕能抓）
- 底部只有「登录后可参与评论」之类的引导，没有 contenteditable / textarea
"""

from __future__ import annotations

import json
import sys
import time

from danmaku_base import make_browser_options
from DrissionPage import ChromiumPage

ROOM = sys.argv[1] if len(sys.argv) > 1 else "https://live.douyin.com/130705998319"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9821

JS = r"""
const hits = [];
const kw = ['登录', '登陆', 'login', 'Log in', 'Sign in', '扫码', '手机号', '密码', '验证码'];
for (const el of document.querySelectorAll('button, a, div, span')) {
  const t = (el.innerText || '').trim();
  if (!t || t.length > 24) continue;
  if (kw.some(k => t.includes(k))) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) {
      hits.push({ tag: el.tagName.toLowerCase(), text: t, cls: (el.className||'').toString().slice(0,80),
                  rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)] });
    }
  }
}
// 页面底部区域（评论区通常在右下）
const bottom = [];
for (const el of document.querySelectorAll('div')) {
  const r = el.getBoundingClientRect();
  if (r.width > 150 && r.height > 30 && r.height < 120 && r.y > window.innerHeight * 0.6) {
    const t = (el.innerText || '').trim().slice(0, 60);
    if (t) bottom.push({ cls: (el.className||'').toString().slice(0,80), text: t,
                         rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)] });
  }
}
return JSON.stringify({
  url: location.href,
  cookieLen: document.cookie.length,
  cookieKeys: document.cookie.split(';').map(s => s.split('=')[0].trim()).filter(Boolean),
  loginHits: hits.slice(0, 20),
  bottom: bottom.slice(0, 15),
});
"""


def main() -> int:
    co, browser = make_browser_options(headless=False, port=PORT)
    print(f"[probe] 启动 {browser}，端口 {PORT}", flush=True)
    page = ChromiumPage(co)
    page.get(ROOM)
    time.sleep(10)
    try:
        v = page.ele("css:video", timeout=3)
        if v:
            v.click()
            time.sleep(3)
    except Exception:
        pass

    d = json.loads(page.run_js(JS))

    print(f"\n地址：{d['url']}")
    print(f"document.cookie 长度：{d['cookieLen']}，键：{d['cookieKeys']}")

    print(f"\n===== 页面上带「登录」字样的可见元素（{len(d['loginHits'])} 个）=====")
    for h in d["loginHits"]:
        print(f"  <{h['tag']}> {h['text']!r}  cls={h['cls']!r}  rect={h['rect']}")

    print(f"\n===== 页面下部区域（评论区一带）=====")
    for b in d["bottom"]:
        print(f"  cls={b['cls']!r}  rect={b['rect']}  text={b['text']!r}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
