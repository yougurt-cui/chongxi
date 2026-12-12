# -*- coding: utf-8 -*-

import asyncio
import os
import random
from asyncio import Task
from typing import Any, Dict, List, Optional, Tuple

from playwright.async_api import (
    BrowserContext,
    BrowserType,
    Page,
    Playwright,
    async_playwright,
)

import config
from base.base_crawler import AbstractCrawler
from proxy.proxy_ip_pool import IpInfoModel, create_ip_pool
from store import douyin as douyin_store
from tools import utils
from tools.cdp_browser import CDPBrowserManager
from var import crawler_type_var, source_keyword_var

from .client import DouYinClient
from .exception import DataFetchError
from .field import PublishTimeType
from .help import parse_video_info_from_url, parse_creator_info_from_url
from .login import DouYinLogin


class DouYinCrawler(AbstractCrawler):
    context_page: Page
    dy_client: DouYinClient
    browser_context: BrowserContext
    cdp_manager: Optional[CDPBrowserManager]

    def __init__(self) -> None:
        self.index_url = "https://www.douyin.com"
        self.cdp_manager = None
        self.ip_proxy_pool = None  # 代理IP池，用于代理自动刷新

    async def start(self) -> None:
        playwright_proxy_format, httpx_proxy_format = None, None
        if config.ENABLE_IP_PROXY:
            self.ip_proxy_pool = await create_ip_pool(config.IP_PROXY_POOL_COUNT, enable_validate_ip=True)
            ip_proxy_info: IpInfoModel = await self.ip_proxy_pool.get_proxy()
            playwright_proxy_format, httpx_proxy_format = utils.format_proxy_info(ip_proxy_info)

        async with async_playwright() as playwright:
            # 根据配置选择启动模式
            if config.ENABLE_CDP_MODE:
                utils.logger.info("[DouYinCrawler] 使用CDP模式启动浏览器")
                self.browser_context = await self.launch_browser_with_cdp(
                    playwright,
                    playwright_proxy_format,
                    None,
                    headless=config.CDP_HEADLESS,
                )
            else:
                utils.logger.info("[DouYinCrawler] 使用标准模式启动浏览器")
                # Launch a browser context.
                chromium = playwright.chromium
                self.browser_context = await self.launch_browser(
                    chromium,
                    playwright_proxy_format,
                    user_agent=None,
                    headless=config.HEADLESS,
                )
                # stealth.min.js is a js script to prevent the website from detecting the crawler.
                from tools.resource_path import resource_path
                await self.browser_context.add_init_script(path=resource_path("libs/stealth.min.js"))

            self.context_page = await self.browser_context.new_page()
            # 设置页面视口大小（确保页面适合屏幕）
            await self.context_page.set_viewport_size({
                "width": getattr(config, 'BROWSER_VIEWPORT_WIDTH', 1366),
                "height": getattr(config, 'BROWSER_VIEWPORT_HEIGHT', 768)
            })
            # 抖音首页资源极重（自动播放视频/长连接），wait_until="load" 常不触发导致导航超时
            # 改用 domcontentloaded，失败则降级到 commit，均失败也不中断（后续走 Cookie 校验）
            try:
                await self.context_page.goto(self.index_url, timeout=45000, wait_until="domcontentloaded")
            except Exception as nav_err:
                utils.logger.warning(f"[DouYinCrawler] 首页导航 domcontentloaded 超时，降级重试: {nav_err}")
                try:
                    await self.context_page.goto(self.index_url, timeout=30000, wait_until="commit")
                except Exception as nav_err2:
                    utils.logger.warning(f"[DouYinCrawler] 首页导航仍然超时，直接继续: {nav_err2}")

            # 降级到 commit 后页面可能停在 about:blank / 跨域文档，此时读 localStorage 会
            # SecurityError（Access is denied for this document），需确认已落在 douyin.com 域
            for _ in range(3):
                try:
                    cur_url = self.context_page.url or ""
                    if "douyin.com" in cur_url:
                        break
                    utils.logger.warning(f"[DouYinCrawler] 当前页面不在抖音域({cur_url})，重新导航")
                    await self.context_page.goto(self.index_url, timeout=45000, wait_until="domcontentloaded")
                except Exception as nav_err3:
                    utils.logger.warning(f"[DouYinCrawler] 落地校验导航失败: {nav_err3}")
            try:
                await self.context_page.wait_for_load_state("domcontentloaded", timeout=20000)
                utils.logger.info(f"[DouYinCrawler] 首页就绪: {self.context_page.url}")
            except Exception as ls_err:
                utils.logger.warning(f"[DouYinCrawler] 等待页面 DOM 就绪超时，继续: {ls_err}")

            self.dy_client = await self.create_douyin_client(httpx_proxy_format)
            if not await self.dy_client.pong(browser_context=self.browser_context):
                login_obj = DouYinLogin(
                    login_type=config.LOGIN_TYPE,
                    login_phone="",  # you phone number
                    browser_context=self.browser_context,
                    context_page=self.context_page,
                    cookie_str=config.COOKIES,
                )
                await login_obj.begin()
                await self.dy_client.update_cookies(browser_context=self.browser_context)
                # 🔐 登录完成后等待页面稳定，通知用户确认
                utils.logger.info("[DouYinCrawler] ✅ 登录检测通过，等待页面稳定...")
                await asyncio.sleep(3)
                # 再次验证登录 Cookie 是否持久化
                if not await self.dy_client.pong(browser_context=self.browser_context):
                    utils.logger.warning("[DouYinCrawler] ⚠️ 登录状态验证失败，但将继续尝试")
                utils.logger.info("[DouYinCrawler] ✅ 登录就绪，可以开始采集")
            crawler_type_var.set(config.CRAWLER_TYPE)
            if config.CRAWLER_TYPE == "search":
                # Search for notes and retrieve their comment information.
                await self.search()
            elif config.CRAWLER_TYPE == "detail":
                # Get the information and comments of the specified post
                await self.get_specified_awemes()
            elif config.CRAWLER_TYPE == "creator":
                # Get the information and comments of the specified creator
                await self.get_creators_and_videos()

            utils.logger.info("[DouYinCrawler.start] Douyin Crawler finished ...")

    async def search(self) -> None:
        utils.logger.info("[DouYinCrawler.search] Begin search douyin keywords")
        dy_limit_count = 10  # douyin limit page fixed value
        start_page = config.START_PAGE  # start page number
        for keyword in config.KEYWORDS.split(","):
            source_keyword_var.set(keyword)
            utils.logger.info(f"[DouYinCrawler.search] Current keyword: {keyword}")
            aweme_list: List[str] = []
            page = 0
            dy_search_id = ""
            while len(aweme_list) < config.CRAWLER_MAX_NOTES_COUNT:
                if page < start_page:
                    utils.logger.info(f"[DouYinCrawler.search] Skip {page}")
                    page += 1
                    continue
                try:
                    utils.logger.info(f"[DouYinCrawler.search] search douyin keyword: {keyword}, page: {page}")
                    posts_res = await self.dy_client.search_info_by_keyword(
                        keyword=keyword,
                        offset=page * dy_limit_count - dy_limit_count,
                        publish_time=PublishTimeType(config.PUBLISH_TIME_TYPE),
                        search_id=dy_search_id,
                    )
                    if posts_res.get("data") is None or posts_res.get("data") == []:
                        utils.logger.info(f"[DouYinCrawler.search] search douyin keyword: {keyword}, page: {page} is empty,{posts_res.get('data')}`")
                        break
                except DataFetchError:
                    utils.logger.error(f"[DouYinCrawler.search] search douyin keyword: {keyword} failed")
                    break

                page += 1
                if "data" not in posts_res:
                    utils.logger.error(f"[DouYinCrawler.search] search douyin keyword: {keyword} failed，账号也许被风控了。")
                    break
                dy_search_id = posts_res.get("extra", {}).get("logid", "")
                for post_item in posts_res.get("data"):
                    # 检查是否已达到目标帖子数量
                    if len(aweme_list) >= config.CRAWLER_MAX_NOTES_COUNT:
                        utils.logger.info(f"[DouYinCrawler.search] 已达到目标帖子数量: {config.CRAWLER_MAX_NOTES_COUNT}，停止爬取")
                        break
                    try:
                        aweme_info: Dict = (post_item.get("aweme_info") or post_item.get("aweme_mix_info", {}).get("mix_items")[0])
                    except (TypeError, IndexError, KeyError):
                        continue
                    aweme_id = aweme_info.get("aweme_id", "")
                    if not aweme_id or aweme_id in aweme_list:
                        continue
                    aweme_list.append(aweme_id)
                    # 保存帖子信息（即使没有评论也要保存）
                    await douyin_store.update_douyin_aweme(aweme_item=aweme_info)
                    await self.get_aweme_media(aweme_item=aweme_info)
                    utils.logger.info(f"[DouYinCrawler.search] 已保存帖子 {aweme_id}，当前总数: {len(aweme_list)}/{config.CRAWLER_MAX_NOTES_COUNT}")
                    # 如果已达到目标数量，立即退出内层循环
                    if len(aweme_list) >= config.CRAWLER_MAX_NOTES_COUNT:
                        break
                # Sleep after each page navigation
                await asyncio.sleep(config.CRAWLER_MAX_SLEEP_SEC)
                utils.logger.info(f"[DouYinCrawler.search] Sleeping for {config.CRAWLER_MAX_SLEEP_SEC} seconds after page {page-1}")
                # 如果已达到目标数量，退出外层循环
                if len(aweme_list) >= config.CRAWLER_MAX_NOTES_COUNT:
                    utils.logger.info(f"[DouYinCrawler.search] 已达到目标帖子数量: {config.CRAWLER_MAX_NOTES_COUNT}，停止搜索")
                    break
            utils.logger.info(f"[DouYinCrawler.search] keyword:{keyword}, 共爬取 {len(aweme_list)} 个帖子，aweme_list:{aweme_list}")
            # 获取评论（即使没有评论的帖子也要保存，所以先保存帖子再获取评论）
            await self.batch_get_note_comments(aweme_list)

    async def get_specified_awemes(self):
        """Get the information and comments of the specified post from URLs or IDs"""
        utils.logger.info("[DouYinCrawler.get_specified_awemes] Parsing video URLs...")
        aweme_id_list = []
        for video_url in config.DY_SPECIFIED_ID_LIST:
            try:
                video_info = parse_video_info_from_url(video_url)

                # 处理短链接
                if video_info.url_type == "short":
                    utils.logger.info(f"[DouYinCrawler.get_specified_awemes] Resolving short link: {video_url}")
                    resolved_url = await self.dy_client.resolve_short_url(video_url)
                    if resolved_url:
                        # 从解析后的URL中提取视频ID
                        video_info = parse_video_info_from_url(resolved_url)
                        utils.logger.info(f"[DouYinCrawler.get_specified_awemes] Short link resolved to aweme ID: {video_info.aweme_id}")
                    else:
                        utils.logger.error(f"[DouYinCrawler.get_specified_awemes] Failed to resolve short link: {video_url}")
                        continue

                aweme_id_list.append(video_info.aweme_id)
                utils.logger.info(f"[DouYinCrawler.get_specified_awemes] Parsed aweme ID: {video_info.aweme_id} from {video_url}")
            except ValueError as e:
                utils.logger.error(f"[DouYinCrawler.get_specified_awemes] Failed to parse video URL: {e}")
                continue

        semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY_NUM)
        task_list = [self.get_aweme_detail(aweme_id=aweme_id, semaphore=semaphore) for aweme_id in aweme_id_list]
        aweme_details = await asyncio.gather(*task_list)
        for aweme_detail in aweme_details:
            if aweme_detail is not None:
                await douyin_store.update_douyin_aweme(aweme_item=aweme_detail)
                await self.get_aweme_media(aweme_item=aweme_detail)
        await self.batch_get_note_comments(aweme_id_list)

    async def get_aweme_detail(self, aweme_id: str, semaphore: asyncio.Semaphore) -> Any:
        """Get note detail"""
        async with semaphore:
            try:
                result = await self.dy_client.get_video_by_id(aweme_id)
                # Sleep after fetching aweme detail
                await asyncio.sleep(config.CRAWLER_MAX_SLEEP_SEC)
                utils.logger.info(f"[DouYinCrawler.get_aweme_detail] Sleeping for {config.CRAWLER_MAX_SLEEP_SEC} seconds after fetching aweme {aweme_id}")
                return result
            except DataFetchError as ex:
                utils.logger.error(f"[DouYinCrawler.get_aweme_detail] Get aweme detail error: {ex}")
                return None
            except KeyError as ex:
                utils.logger.error(f"[DouYinCrawler.get_aweme_detail] have not fund note detail aweme_id:{aweme_id}, err: {ex}")
                return None

    async def batch_get_note_comments(self, aweme_list: List[str]) -> None:
        """
        Batch get note comments
        """
        if not config.ENABLE_GET_COMMENTS:
            utils.logger.info(f"[DouYinCrawler.batch_get_note_comments] Crawling comment mode is not enabled")
            # 即使不获取评论，也要为每个帖子保存一行（评论为none）
            await self._save_empty_comments_for_awemes(aweme_list)
            return

        # 记录哪些帖子有评论
        awemes_with_comments = set()
        
        # 创建一个包装函数来跟踪哪些帖子有评论
        original_callback = douyin_store.batch_update_dy_aweme_comments
        
        async def tracked_callback(aweme_id: str, comments: List[Dict]):
            # 检查是否有有效的评论数据（不仅检查列表是否为空，还要检查评论内容）
            has_valid_comments = False
            if comments and len(comments) > 0:
                # 检查是否有至少一条有效评论（有text或content字段且不为空）
                for comment in comments:
                    comment_text = comment.get("text", "") or comment.get("content", "")
                    if comment_text and comment_text.strip():
                        has_valid_comments = True
                        break
                    # 即使text为空，如果有cid也算有效（可能是图片评论等）
                    if comment.get("cid"):
                        has_valid_comments = True
                        break
            
            if has_valid_comments:
                awemes_with_comments.add(aweme_id)
                utils.logger.info(f"[DouYinCrawler.batch_get_note_comments] 帖子 {aweme_id} 有 {len(comments)} 条评论")
            else:
                utils.logger.debug(f"[DouYinCrawler.batch_get_note_comments] 帖子 {aweme_id} 的评论列表为空或无效")
            
            await original_callback(aweme_id, comments)
        
        # 临时替换回调函数
        douyin_store.batch_update_dy_aweme_comments = tracked_callback
        
        task_list: List[Task] = []
        semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY_NUM)
        for aweme_id in aweme_list:
            task = asyncio.create_task(self.get_comments(aweme_id, semaphore), name=aweme_id)
            task_list.append(task)
        if len(task_list) > 0:
            # 等待所有任务完成，并捕获异常避免程序崩溃
            done, pending = await asyncio.wait(task_list, return_when=asyncio.ALL_COMPLETED)
            # 取消未完成的任务
            for task in pending:
                task.cancel()
            # 检查已完成任务是否有异常（但不抛出，避免影响主流程）
            for task in done:
                try:
                    await task
                except Exception:
                    pass  # 忽略任务中的异常，因为数据已经保存
        
        # 恢复原始回调函数
        douyin_store.batch_update_dy_aweme_comments = original_callback
        
        # 为没有评论的帖子保存一行（评论为none）
        awemes_without_comments = set(aweme_list) - awemes_with_comments
        if awemes_without_comments:
            utils.logger.info(f"[DouYinCrawler.batch_get_note_comments] {len(awemes_without_comments)} 个帖子没有评论，保存空评论记录")
            await self._save_empty_comments_for_awemes(list(awemes_without_comments))
    
    async def _save_empty_comments_for_awemes(self, aweme_list: List[str]) -> None:
        """为没有评论的帖子保存一行空评论记录（评论为none）"""
        from store.douyin import _aweme_info_cache
        for aweme_id in aweme_list:
            aweme_info = _aweme_info_cache.get(aweme_id, {})
            if not aweme_info:
                # 如果缓存中没有，尝试从已保存的内容中获取
                utils.logger.warning(f"[DouYinCrawler._save_empty_comments_for_awemes] 帖子 {aweme_id} 信息不在缓存中，跳过")
                continue
            
            # 保存空评论记录（没有评论时，评论时间为空）
            empty_comment_item = {
                "aweme_id": aweme_id,
                "标题": aweme_info.get("title", ""),
                "内容": aweme_info.get("desc", ""),
                "帖子点赞量": aweme_info.get("liked_count", "0"),
                "评论": "none",  # 没有评论时标记为none
                "评论时间": "",  # 没有评论时时间为空
                "检索词": aweme_info.get("source_keyword", ""),
                "评论IP地址": "",
            }
            await douyin_store.DouyinStoreFactory.create_store().store_comment(comment_item=empty_comment_item)

    async def get_comments(self, aweme_id: str, semaphore: asyncio.Semaphore) -> None:
        async with semaphore:
            try:
                # 每个帖子最多获取1000条评论，如果不足1000条，有多少找多少
                crawl_interval = config.CRAWLER_MAX_SLEEP_SEC
                utils.logger.info(f"[DouYinCrawler.get_comments] 开始获取帖子 {aweme_id} 的评论，最多 {config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES} 条")
                await self.dy_client.get_aweme_all_comments(
                    aweme_id=aweme_id,
                    crawl_interval=crawl_interval,
                    is_fetch_sub_comments=config.ENABLE_GET_SUB_COMMENTS,
                    callback=douyin_store.batch_update_dy_aweme_comments,
                    max_count=config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES,
                )
                # Sleep after fetching comments
                await asyncio.sleep(crawl_interval)
                utils.logger.info(f"[DouYinCrawler.get_comments] Sleeping for {crawl_interval} seconds after fetching comments for aweme {aweme_id}")
                utils.logger.info(f"[DouYinCrawler.get_comments] aweme_id: {aweme_id} comments have all been obtained and filtered ...")
            except DataFetchError as e:
                utils.logger.error(f"[DouYinCrawler.get_comments] aweme_id: {aweme_id} get comments failed, error: {e}")
            except (ConnectionError, OSError) as e:
                # 网络连接错误，可能是程序关闭时连接中断，不影响已保存的数据
                utils.logger.warning(f"[DouYinCrawler.get_comments] aweme_id: {aweme_id} 网络连接中断（可能是程序关闭导致），已保存的数据不受影响")
            except Exception as e:
                # 捕获其他异常，避免程序崩溃
                error_msg = str(e).lower()
                if "connection" in error_msg or "connect" in error_msg:
                    utils.logger.warning(f"[DouYinCrawler.get_comments] aweme_id: {aweme_id} 网络连接问题，已保存的数据不受影响")
                else:
                    utils.logger.error(f"[DouYinCrawler.get_comments] aweme_id: {aweme_id} 获取评论时出错: {e}")

    async def get_creators_and_videos(self) -> None:
        """
        Get the information and videos of the specified creator from URLs or IDs
        """
        utils.logger.info("[DouYinCrawler.get_creators_and_videos] Begin get douyin creators")
        utils.logger.info("[DouYinCrawler.get_creators_and_videos] Parsing creator URLs...")

        for creator_url in config.DY_CREATOR_ID_LIST:
            try:
                creator_info_parsed = parse_creator_info_from_url(creator_url)
                user_id = creator_info_parsed.sec_user_id
                utils.logger.info(f"[DouYinCrawler.get_creators_and_videos] Parsed sec_user_id: {user_id} from {creator_url}")
            except ValueError as e:
                utils.logger.error(f"[DouYinCrawler.get_creators_and_videos] Failed to parse creator URL: {e}")
                continue

            creator_info: Dict = await self.dy_client.get_user_info(user_id)
            if creator_info:
                await douyin_store.save_creator(user_id, creator=creator_info)

            # Get all video information of the creator
            all_video_list = await self.dy_client.get_all_user_aweme_posts(sec_user_id=user_id, callback=self.fetch_creator_video_detail)

            video_ids = [video_item.get("aweme_id") for video_item in all_video_list]
            await self.batch_get_note_comments(video_ids)

    async def fetch_creator_video_detail(self, video_list: List[Dict]):
        """
        Concurrently obtain the specified post list and save the data
        """
        semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY_NUM)
        task_list = [self.get_aweme_detail(post_item.get("aweme_id"), semaphore) for post_item in video_list]

        note_details = await asyncio.gather(*task_list)
        for aweme_item in note_details:
            if aweme_item is not None:
                await douyin_store.update_douyin_aweme(aweme_item=aweme_item)
                await self.get_aweme_media(aweme_item=aweme_item)

    async def create_douyin_client(self, httpx_proxy: Optional[str]) -> DouYinClient:
        """Create douyin client"""
        # CDP 模式下 cookies() 可能失败，fallback 到空 Cookie
        try:
            cookie_str, cookie_dict = utils.convert_cookies(await self.browser_context.cookies())  # type: ignore
        except Exception:
            utils.logger.warning("[DouYinCrawler] CDP 模式无法读取 Cookie，使用空 Cookie")
            cookie_str, cookie_dict = "", {}
        # 等待页面稳定后再获取 UA，避免页面导航导致 Execution context destroyed
        for attempt in range(3):
            try:
                user_agent = await self.context_page.evaluate("() => navigator.userAgent")
                break
            except Exception as e:
                if attempt < 2:
                    utils.logger.warning(f"[DouYinCrawler] 获取UA失败(attempt {attempt+1}/3): {e}, 等待页面稳定...")
                    await asyncio.sleep(1)
                else:
                    raise
        douyin_client = DouYinClient(
            proxy=httpx_proxy,
            headers={
                "User-Agent": user_agent,
                "Cookie": cookie_str,
                "Host": "www.douyin.com",
                "Origin": "https://www.douyin.com/",
                "Referer": "https://www.douyin.com/",
                "Content-Type": "application/json;charset=UTF-8",
            },
            playwright_page=self.context_page,
            cookie_dict=cookie_dict,
            proxy_ip_pool=self.ip_proxy_pool,  # 传递代理池用于自动刷新
        )
        return douyin_client

    async def launch_browser(
        self,
        chromium: BrowserType,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """Launch browser and create browser context"""
        if config.SAVE_LOGIN_STATE:
            user_data_dir = os.path.join(os.getcwd(), "browser_data", config.USER_DATA_DIR % config.PLATFORM)  # type: ignore
            browser_context = await chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                accept_downloads=True,
                headless=headless,
                proxy=playwright_proxy,  # type: ignore
                viewport={
                    "width": getattr(config, 'BROWSER_VIEWPORT_WIDTH', 1366),
                    "height": getattr(config, 'BROWSER_VIEWPORT_HEIGHT', 768)
                },
                user_agent=user_agent,
            )  # type: ignore
            return browser_context
        else:
            browser = await chromium.launch(headless=headless, proxy=playwright_proxy)  # type: ignore
            browser_context = await browser.new_context(
                viewport={
                    "width": getattr(config, 'BROWSER_VIEWPORT_WIDTH', 1366),
                    "height": getattr(config, 'BROWSER_VIEWPORT_HEIGHT', 768)
                },
                user_agent=user_agent
            )
            return browser_context

    async def launch_browser_with_cdp(
        self,
        playwright: Playwright,
        playwright_proxy: Optional[Dict],
        user_agent: Optional[str],
        headless: bool = True,
    ) -> BrowserContext:
        """
        使用CDP模式启动浏览器
        """
        try:
            self.cdp_manager = CDPBrowserManager()
            browser_context = await self.cdp_manager.launch_and_connect(
                playwright=playwright,
                playwright_proxy=playwright_proxy,
                user_agent=user_agent,
                headless=headless,
            )

            # 添加反检测脚本
            await self.cdp_manager.add_stealth_script()

            # 显示浏览器信息
            browser_info = await self.cdp_manager.get_browser_info()
            utils.logger.info(f"[DouYinCrawler] CDP浏览器信息: {browser_info}")

            return browser_context

        except Exception as e:
            utils.logger.error(f"[DouYinCrawler] CDP模式启动失败，回退到标准模式: {e}")
            # 回退到标准模式
            chromium = playwright.chromium
            return await self.launch_browser(chromium, playwright_proxy, user_agent, headless)

    async def close(self) -> None:
        """Close browser context"""
        # 如果使用CDP模式，需要特殊处理
        if self.cdp_manager:
            await self.cdp_manager.cleanup()
            self.cdp_manager = None
        else:
            await self.browser_context.close()
        utils.logger.info("[DouYinCrawler.close] Browser context closed ...")

    async def get_aweme_media(self, aweme_item: Dict):
        """
        获取抖音媒体，自动判断媒体类型是短视频还是帖子图片并下载

        Args:
            aweme_item (Dict): 抖音作品详情
        """
        if not config.ENABLE_GET_MEIDAS:
            utils.logger.info(f"[DouYinCrawler.get_aweme_media] Crawling image mode is not enabled")
            return
        # 笔记 urls 列表，若为短视频类型则返回为空列表
        note_download_url: List[str] = douyin_store._extract_note_image_list(aweme_item)
        # 视频 url，永远存在，但为短视频类型时的文件其实是音频文件
        video_download_url: str = douyin_store._extract_video_download_url(aweme_item)
        # TODO: 抖音并没采用音视频分离的策略，故音频可从原视频中分离，暂不提取
        if note_download_url:
            await self.get_aweme_images(aweme_item)
        else:
            await self.get_aweme_video(aweme_item)

    async def get_aweme_images(self, aweme_item: Dict):
        """
        get aweme images. please use get_aweme_media

        Args:
            aweme_item (Dict): 抖音作品详情
        """
        if not config.ENABLE_GET_MEIDAS:
            return
        aweme_id = aweme_item.get("aweme_id")
        # 笔记 urls 列表，若为短视频类型则返回为空列表
        note_download_url: List[str] = douyin_store._extract_note_image_list(aweme_item)

        if not note_download_url:
            return
        picNum = 0
        for url in note_download_url:
            if not url:
                continue
            content = await self.dy_client.get_aweme_media(url)
            await asyncio.sleep(random.random())
            if content is None:
                continue
            extension_file_name = f"{picNum:>03d}.jpeg"
            picNum += 1
            await douyin_store.update_dy_aweme_image(aweme_id, content, extension_file_name)

    async def get_aweme_video(self, aweme_item: Dict):
        """
        get aweme videos. please use get_aweme_media

        Args:
            aweme_item (Dict): 抖音作品详情
        """
        if not config.ENABLE_GET_MEIDAS:
            return
        aweme_id = aweme_item.get("aweme_id")

        # 视频 url，永远存在，但为短视频类型时的文件其实是音频文件
        video_download_url: str = douyin_store._extract_video_download_url(aweme_item)

        if not video_download_url:
            return
        content = await self.dy_client.get_aweme_media(video_download_url)
        await asyncio.sleep(random.random())
        if content is None:
            return
        extension_file_name = f"video.mp4"
        await douyin_store.update_dy_aweme_video(aweme_id, content, extension_file_name)
