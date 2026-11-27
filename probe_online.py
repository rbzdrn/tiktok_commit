# -*- coding: utf-8 -*-
"""探一下直播间页面上「在线人数/点赞」这些数字藏在哪。"""
import sys, time, re
sys.path.insert(0, r"D:\tiktok")
from DrissionPage import ChromiumPage, ChromiumOptions

room = sys.argv[1] if len(sys.argv) > 1 else "213378626117"
opt = ChromiumOptions()
opt.set_argument("--mute-audio")
page = ChromiumPage(opt)
page.get(f"https://live.douyin.com/{room}")
time.sleep(6)
try:
    v = page.ele("css:video", timeout=3)
    if v:
        v.click()
except Exception as e:
    print("click fail", e)
time.sleep(4)

print("TITLE:", page.title)

# 所有 data-e2e 属性
try:
    vals = page.run_js("""
      const out=[];
      document.querySelectorAll('[data-e2e]').forEach(e=>{
        const t=(e.innerText||'').trim();
        if(t && t.length<40) out.push(e.getAttribute('data-e2e')+' | '+t.replace(/\\n/g,' / '));
      });
      return out.slice(0,80);
    """)
    for v in vals:
        print("E2E:", v)
except Exception as e:
    print("e2e fail", e)

# 含「人在线」「点赞」文本的元素
try:
    vals = page.run_js("""
      const out=[];
      document.querySelectorAll('span,div,p').forEach(e=>{
        if(e.children.length) return;
        const t=(e.innerText||'').trim();
        if(!t || t.length>30) return;
        if(/在线|人看过|点赞|万/.test(t)) out.push((e.className||'')+' | '+t);
      });
      return [...new Set(out)].slice(0,60);
    """)
    for v in vals:
        print("TXT:", v)
except Exception as e:
    print("txt fail", e)

page.quit()
