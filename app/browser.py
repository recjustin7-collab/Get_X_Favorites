"""Manual login only. Does not read cookies, scrape pages, or call private APIs."""
import asyncio
import os
from playwright.async_api import async_playwright


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch_persistent_context('/profile',headless=False,
                      chromium_sandbox=True,proxy=({'server':os.environ['BROWSER_PROXY_SERVER']} if os.getenv('BROWSER_PROXY_SERVER') else None),viewport={'width':1280,'height':800})
        closed = asyncio.Event()
        browser.on('close',lambda _:closed.set())
        page = browser.pages[0] if browser.pages else await browser.new_page()
        try:
            await page.goto('https://x.com/i/flow/login',wait_until='domcontentloaded',timeout=30000)
        except Exception:
            print('X 页面未完成加载，请在远程浏览器人工检查；没有自动重试。')
        print('人工登录浏览器已打开。遇到验证码或访问限制请停止；登录不会提供官方 API 授权。')
        await closed.wait()


if __name__=='__main__':
    asyncio.run(main())
