# -*- coding: utf-8 -*-
"""列出抖音直播首页的直播间（房间号 + 标题 + 人气），用来挑一个热闹的房间测试。

用法：python douyin/pick_room.py
"""
import json
import time

from DrissionPage import ChromiumOptions, ChromiumPage

co = ChromiumOptions()
co.set_argument("--disable-blink-features=AutomationControlled")
co.set_argument("--mute-audio")
co.set_argument("--window-size=1600,1000")
page = ChromiumPage(co)
page.get("https://live.douyin.com/")
time.sleep(8)

js = r"""
const out = [];
const seen = new Set();
document.querySelectorAll('a[href*="live.douyin.com/"]').forEach(a => {
  const href = a.getAttribute('href') || '';
  const m = href.match(/live\.douyin\.com\/(\d+)/);
  if (!m || seen.has(m[1])) return;
  seen.add(m[1]);
  // 往上找卡片容器：带 livecard-title 的那层
  let card = a;
  let title = '';
  for (let i = 0; i < 8 && card.parentElement; i++) {
    card = card.parentElement;
    const t = card.querySelector("[data-e2e='livecard-title']");
    if (t) { title = (t.innerText || '').trim().replace(/\n/g, ' '); break; }
  }
  out.push({rid: m[1], title: title.slice(0, 60)});
});
return out;
"""
rows = page.run_js(js) or []
print(f"共 {len(rows)} 个直播间\n")
for r in rows:
    print(f"{r['rid']:<16} {r['title']}")

with open("rooms.json", "w", encoding="utf-8") as f:
    json.dump(rows, f, ensure_ascii=False, indent=1)
print("\n已写入 rooms.json")
page.quit()
