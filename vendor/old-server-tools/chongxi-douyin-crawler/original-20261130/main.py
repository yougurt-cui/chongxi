import asyncio
import importlib
import signal
import sys
from typing import Optional

# 先确保配置正确，再导入其他模块
# 检查并修复配置（如果缺少缓存配置）
try:
    with open('config/base_config.py', 'r', encoding='utf-8') as f:
        config_content = f.read()
    if 'CACHE_TYPE_MEMORY' not in config_content:
        # 添加缓存配置
        config_content = config_content.replace(
            'from .dy_config import *',
            '# 缓存类型配置\nCACHE_TYPE_REDIS = "redis"\nCACHE_TYPE_MEMORY = "memory"\nCACHE_TYPE = CACHE_TYPE_MEMORY  # 默认使用内存缓存\n\nfrom .dy_config import *'
        )
        with open('config/base_config.py', 'w', encoding='utf-8') as f:
            f.write(config_content)
except:
    pass

import cmd_arg
from base.base_crawler import AbstractCrawler
from media_platform.douyin import DouYinCrawler
from var import data_save_mode_var
from config_updater import update_config_from_settings

# ==================== 简单配置（推荐使用 settings.py）====================
try:
    import settings
    KEYWORD = settings.KEYWORD
    POST_COUNT = settings.POST_COUNT
    COMMENTS_PER_POST = settings.COMMENTS_PER_POST
    GET_COMMENTS = settings.GET_COMMENTS
    GET_SUB_COMMENTS = settings.GET_SUB_COMMENTS
    WINDOW_WIDTH = settings.WINDOW_WIDTH
    WINDOW_HEIGHT = settings.WINDOW_HEIGHT
    LOGIN_TYPE = settings.LOGIN_TYPE
    SAVE_FORMAT = settings.SAVE_FORMAT
    HEADLESS = settings.HEADLESS
except ImportError:
    KEYWORD = "宠物剪刀"
    POST_COUNT = 50
    COMMENTS_PER_POST = 1000
    GET_COMMENTS = True
    GET_SUB_COMMENTS = True
    WINDOW_WIDTH = 1200
    WINDOW_HEIGHT = 800
    LOGIN_TYPE = "qrcode"
    SAVE_FORMAT = "csv"
    HEADLESS = False


class CrawlerFactory:
    CRAWLERS = {
        "dy": DouYinCrawler,
    }

    @staticmethod
    def create_crawler(platform: str) -> AbstractCrawler:
        crawler_class = CrawlerFactory.CRAWLERS.get(platform)
        if not crawler_class:
            raise ValueError("Invalid Media Platform Currently only supported dy (抖音)")
        return crawler_class()


crawler: Optional[AbstractCrawler] = None


async def main():
    global crawler

    args = await cmd_arg.parse_cmd()

    # 更新配置文件（与 test_crawler.py 保持一致）
    print("=" * 60)
    print("抖音数据爬取工具")
    print("=" * 60)
    print("正在更新配置...")
    
    if update_config_from_settings(
        keyword=KEYWORD,
        post_count=POST_COUNT,
        comments_per_post=COMMENTS_PER_POST,
        window_width=WINDOW_WIDTH,
        window_height=WINDOW_HEIGHT,
        get_comments=GET_COMMENTS,
        get_sub_comments=GET_SUB_COMMENTS,
        backup=True
    ):
        print(f"✓ 已更新配置:")
        print(f"  - 关键词: {KEYWORD}")
        print(f"  - 帖子数量: {POST_COUNT}")
        print(f"  - 每个帖子评论数: {COMMENTS_PER_POST}")
        print(f"  - 浏览器窗口: {WINDOW_WIDTH}x{WINDOW_HEIGHT}")
        print(f"  - 获取评论: {GET_COMMENTS}")
        print(f"  - 获取二级评论: {GET_SUB_COMMENTS}")
    else:
        print("✗ 配置更新失败，使用默认配置")
    
    # 重新加载 config 模块以应用更新后的配置
    if 'config' in sys.modules:
        importlib.reload(sys.modules['config'])
    import config
    
    # 应用简单配置到系统配置（确保运行时使用最新配置）
    config.KEYWORDS = KEYWORD
    config.CRAWLER_MAX_NOTES_COUNT = POST_COUNT
    config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = COMMENTS_PER_POST
    config.ENABLE_GET_COMMENTS = GET_COMMENTS
    config.ENABLE_GET_SUB_COMMENTS = GET_SUB_COMMENTS
    config.LOGIN_TYPE = LOGIN_TYPE
    config.SAVE_DATA_OPTION = SAVE_FORMAT
    config.HEADLESS = HEADLESS
    
    # 设置浏览器窗口大小
    config.BROWSER_VIEWPORT_WIDTH = WINDOW_WIDTH
    config.BROWSER_VIEWPORT_HEIGHT = WINDOW_HEIGHT
    
    # 设置数据保存模式为正式模式
    data_save_mode_var.set("prod")
    
    # 显示当前配置
    print("=" * 60)
    print("当前运行配置:")
    print(f"  - 关键词: {KEYWORD}")
    print(f"  - 目标帖子数: {POST_COUNT}")
    print(f"  - 每个帖子评论数: {COMMENTS_PER_POST}")
    print(f"  - 浏览器窗口: {WINDOW_WIDTH}x{WINDOW_HEIGHT}")
    print(f"  - 保存格式: {SAVE_FORMAT}")
    print("=" * 60)
    print(f"💡 提示: 修改配置请编辑 settings.py 文件")
    print("=" * 60)
    print()

    crawler = CrawlerFactory.create_crawler(platform=config.PLATFORM)
    await crawler.start()


async def async_cleanup():
    global crawler
    if crawler:
        if hasattr(crawler, 'cdp_manager') and crawler.cdp_manager:
            try:
                await crawler.cdp_manager.cleanup(force=True)
            except Exception as e:
                error_msg = str(e).lower()
                if "closed" not in error_msg and "disconnected" not in error_msg:
                    print(f"[Main] 清理CDP浏览器时出错: {e}")

        elif hasattr(crawler, 'browser_context') and crawler.browser_context:
            try:
                if hasattr(crawler.browser_context, 'pages'):
                    await crawler.browser_context.close()
            except Exception as e:
                error_msg = str(e).lower()
                if "closed" not in error_msg and "disconnected" not in error_msg:
                    print(f"[Main] 关闭浏览器上下文时出错: {e}")


def cleanup():
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(async_cleanup())
        loop.close()
    except Exception as e:
        print(f"[Main] 清理时出错: {e}")


def signal_handler(signum, _frame):
    print(f"\n[Main] 收到中断信号 {signum}，正在清理资源...")
    cleanup()
    sys.exit(0)

if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        asyncio.get_event_loop().run_until_complete(main())
    except KeyboardInterrupt:
        print("\n[Main] 收到键盘中断，正在清理资源...")
    finally:
        cleanup()
