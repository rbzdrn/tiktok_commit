"""最小验证：DrissionPage 能不能打开浏览器、能不能读到页面。不涉及任何弹幕逻辑。"""
import time

from DrissionPage import ChromiumPage

from danmaku_base import make_browser_options

print("1. 生成浏览器配置……", flush=True)
co, name = make_browser_options(headless=False, port=9721)
print(f"   浏览器 = {name}", flush=True)

print("2. 启动浏览器……", flush=True)
t0 = time.time()
page = ChromiumPage(co)
print(f"   ✓ 启动成功，耗时 {time.time() - t0:.1f} 秒", flush=True)

print("3. 打开一个普通网页……", flush=True)
page.get("https://www.baidu.com")
time.sleep(2)
print(f"   ✓ 标题 = {page.title!r}", flush=True)

print("4. 打开抖音直播间……", flush=True)
page.get("https://live.douyin.com/130705998319")
time.sleep(10)
print(f"   ✓ 标题 = {page.title!r}", flush=True)
print(f"   ✓ 地址 = {page.url!r}", flush=True)

n = page.run_js("return document.querySelectorAll(\"[class*='webcast-chatroom___item']\").length")
print(f"   ✓ 页面里弹幕节点数 = {n}", flush=True)

print("\n结论：DrissionPage 能正常打开浏览器并读取页面。", flush=True)
page.quit()
