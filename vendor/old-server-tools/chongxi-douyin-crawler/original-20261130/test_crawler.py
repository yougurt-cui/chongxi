# -*- coding: utf-8 -*-
"""
抖音爬虫测试脚本
只爬取5个帖子，每个帖子最多50条评论
用于快速测试功能
"""

import sys
import os
import asyncio
import re
from datetime import datetime

from pydantic_core.core_schema import none_schema

# 添加项目路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ==================== 测试模式配置（强制使用测试配置）====================
# test_crawler.py 始终使用测试模式配置，不受 settings.py 中的 TEST_MODE 影响
try:
    import settings
    # 强制使用测试配置
    KEYWORD = settings.TEST_KEYWORD
    POST_COUNT = settings.TEST_POST_COUNT
    COMMENTS_PER_POST = settings.TEST_COMMENTS_PER_POST
    GET_COMMENTS = settings.TEST_GET_COMMENTS
    GET_SUB_COMMENTS = settings.TEST_GET_SUB_COMMENTS
    # 通用配置（测试和正式都使用）
    WINDOW_WIDTH = settings.WINDOW_WIDTH
    WINDOW_HEIGHT = settings.WINDOW_HEIGHT
except (ImportError, AttributeError):

# 如果 settings.py 不存在或缺少配置，使用默认测试值
    KEYWORD = "宠物剪刀"
    POST_COUNT = 5
    COMMENTS_PER_POST = 50
    GET_COMMENTS = True
    GET_SUB_COMMENTS = True
    WINDOW_WIDTH = 1200
    WINDOW_HEIGHT = 800
# =========================================================

# 导入配置更新工具
from config_updater import update_config_from_settings, restore_config
from var import data_save_mode_var

def update_test_config(keyword: str = None, post_count: int = None, comments_per_post: int = None):
    """更新测试配置"""
    # 如果没有提供参数，从 settings.py 读取
    if keyword is None:
        keyword = KEYWORD
    if post_count is None:
        post_count = POST_COUNT
    if comments_per_post is None:
        comments_per_post = COMMENTS_PER_POST
    
    # 使用统一的配置更新函数
    if update_config_from_settings(
        keyword=keyword,
        post_count=post_count,
        comments_per_post=comments_per_post,
        window_width=WINDOW_WIDTH,
        window_height=WINDOW_HEIGHT,
        get_comments=GET_COMMENTS,
        get_sub_comments=GET_SUB_COMMENTS,
        backup=True
    ):
        print(f"✓ 已更新测试配置:")
        print(f"  - 关键词: {keyword}")
        print(f"  - 帖子数量: {post_count}")
        print(f"  - 每个帖子评论数: {comments_per_post}")
        print(f"  - 浏览器窗口: {WINDOW_WIDTH}x{WINDOW_HEIGHT}")
        return True
    return False

async def run_test_crawler():
    """运行测试爬虫"""
    try:
        # 设置数据保存模式为测试模式
        data_save_mode_var.set("test")
        
        # 重新导入config模块，确保使用更新后的配置
        import importlib
        if 'config' in sys.modules:
            importlib.reload(sys.modules['config'])
        import config
        from media_platform.douyin import DouYinCrawler
        
        # 使用测试配置的期望值
        expected_post_count = POST_COUNT
        expected_comments_count = COMMENTS_PER_POST
        
        # 验证配置是否正确
        if config.CRAWLER_MAX_NOTES_COUNT != expected_post_count:
            print(f"⚠️  警告: 帖子数量配置不正确，期望{expected_post_count}，实际{config.CRAWLER_MAX_NOTES_COUNT}")
        if config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES != expected_comments_count:
            print(f"⚠️  警告: 评论数量配置不正确，期望{expected_comments_count}，实际{config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES}")
        
        print("\n" + "=" * 50)
        print("开始测试爬取")
        print("=" * 50)
        print(f"关键词: {config.KEYWORDS}")
        print(f"目标帖子数: {config.CRAWLER_MAX_NOTES_COUNT} (必须严格等于{expected_post_count})")
        print(f"每个帖子评论数: {config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES} (必须严格等于{expected_comments_count})")
        print(f"开始时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("=" * 50)
        
        crawler = DouYinCrawler()
        await crawler.start()
        
        print("\n" + "=" * 50)
        print("测试爬取完成")
        print("=" * 50)
        print(f"结束时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        
        # 检查输出文件并验证数量（测试模式保存在 test/ 子目录）
        from tools.utils import utils
        date_str = utils.get_current_datetime()
        contents_file = f"data/douyin/csv/test/search_contents_{date_str}.csv"
        comments_file = f"data/douyin/csv/test/search_comments_{date_str}.csv"
        
        # 使用测试配置的期望值
        expected_post_count = POST_COUNT
        expected_comments_per_post = COMMENTS_PER_POST
        
        print("\n输出文件验证:")
        if os.path.exists(contents_file):
            with open(contents_file, 'r', encoding='utf-8') as f:
                lines = len(f.readlines()) - 1  # 减去表头
            status = "✓" if lines == expected_post_count else "⚠️"
            print(f"  {status} {contents_file} ({lines} 条帖子, 期望: {expected_post_count} 条)")
        else:
            print(f"  ✗ {contents_file} (未找到)")
        
        if os.path.exists(comments_file):
            with open(comments_file, 'r', encoding='utf-8') as f:
                lines = len(f.readlines()) - 1  # 减去表头
            # 每个帖子最多 expected_comments_per_post 条评论
            max_expected_comments = expected_post_count * expected_comments_per_post
            min_expected_comments = expected_post_count  # 至少每个帖子1条（包括none）
            status = "✓" if min_expected_comments <= lines <= max_expected_comments else "⚠️"
            print(f"  {status} {comments_file} ({lines} 条评论, 期望范围: {min_expected_comments}-{max_expected_comments} 条)")
        else:
            print(f"  ✗ {comments_file} (未找到)")
        
        print("=" * 50)
        
    except KeyboardInterrupt:
        print("\n用户中断测试")
    except Exception as e:
        print(f"\n✗ 测试运行出错: {e}")
        import traceback
        traceback.print_exc()

def main():
    """主函数"""
    print("=" * 60)
    print("抖音爬虫测试脚本 - 小白版")
    print("=" * 60)
    print("测试配置:")
    print(f"  - 帖子数量: {POST_COUNT}")
    print(f"  - 每个帖子评论数: {COMMENTS_PER_POST}")
    print("=" * 60)
    print(f"\n📝 当前关键词: {KEYWORD}")
    print(f"🖥️  浏览器窗口: {WINDOW_WIDTH}x{WINDOW_HEIGHT}")
    print(f"💡 提示: 修改配置请编辑 settings.py 文件")
    print("=" * 60)
    
    # 更新配置（确保测试参数正确）
    print("\n[1/2] 更新测试配置...")
    if not update_test_config(KEYWORD, POST_COUNT, COMMENTS_PER_POST):
        print("✗ 配置更新失败")
        return 1
    
    # 运行测试
    print("\n[2/2] 运行测试爬虫...")
    try:
        asyncio.run(run_test_crawler())
        
        # 自动恢复配置（测试完成后）
        print("\n正在恢复原始配置...")
        restore_config()
        
        return 0
    except KeyboardInterrupt:
        print("\n\n用户中断")
        restore_config()
        return 1
    except Exception as e:
        print(f"\n✗ 测试失败: {e}")
        restore_config()
        return 1

if __name__ == "__main__":
    sys.exit(main())

