"""Private server desktop and IPC for the installed MediaCrawler release."""
import asyncio
import json
import os
from pathlib import Path


async def serve():
    # The native package starts its in-memory cache on the importing event loop.
    from native_crawler import CheckpointCrawler, collect_post, config, discover
    from playwright.async_api import async_playwright

    config.ENABLE_IP_PROXY = False
    config.ENABLE_GET_MEIDAS = False
    config.ENABLE_GET_COMMENTS = True
    config.ENABLE_GET_SUB_COMMENTS = True
    config.CRAWLER_MAX_NOTES_COUNT = 10
    config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = 200
    config.SAVE_DATA_OPTION = "csv"
    runtime = Path(os.environ["RUNTIME_DIRECTORY"]).resolve()
    lock = asyncio.Lock()
    async with async_playwright() as playwright:
        ctx = await playwright.chromium.launch_persistent_context(
            os.getenv("DY_PROFILE",str(runtime/"profile")), executable_path=os.getenv("DY_BROWSER_BIN","/usr/bin/google-chrome"),
            headless=False, chromium_sandbox=True, no_viewport=True, locale="zh-CN",
            args=["--start-maximized","--autoplay-policy=user-gesture-required"])
        home = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await home.goto("https://www.douyin.com/", wait_until="domcontentloaded")
        crawler = CheckpointCrawler()
        crawler.browser_context, crawler.context_page = ctx, home

        async def account():
            if await home.evaluate("""() => /验证/.test(document.title) || [...document.querySelectorAll('iframe')].some(
                e=>/captcha|verifycenter/i.test(e.src)&&e.getBoundingClientRect().height>0)"""):
                return "verification"
            signed = await home.evaluate("""() => location.hostname==='www.douyin.com' &&
              [...document.querySelectorAll('a[href*="/user/self"] img')].some(e=>e.getBoundingClientRect().height>0)""")
            return "ready" if signed else "login"

        async def dispatch(query):
            action = query["action"]
            if action == "login":
                await home.bring_to_front()
                button = home.get_by_text("登录",exact=True).last
                if await account() == "login" and await button.is_visible():
                    await button.click(timeout=3000)
            if action in ("status","login"):
                return await account()
            if action not in ("search","post"):
                raise ValueError("未知操作")
            async with lock:
                if await account() != "ready":
                    raise ValueError("请在抖音官方窗口完成登录或验证")
                crawler.dy_client = await crawler.create_douyin_client(None)
                if not await crawler.dy_client.pong(browser_context=ctx):
                    raise ValueError("原爬虫会话需要本人确认")
                task = discover(crawler,query["term"]) if action == "search" else collect_post(crawler,query["source"])
                return await asyncio.wait_for(task,timeout=600)

        async def handle(reader, writer):
            try:
                query = json.loads(await asyncio.wait_for(reader.readline(),10))
                reply = {"result":await dispatch(query)}
            except ValueError as error:
                reply = {"error":str(error)[:200]}
            except Exception as error:
                reply = {"error":"原爬虫操作失败："+type(error).__name__}
            try:
                writer.write(json.dumps(reply,ensure_ascii=False).encode()+b"\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        socket = runtime/"worker.sock"
        socket.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(handle,path=socket,limit=256*1024)
        socket.chmod(0o600)
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
