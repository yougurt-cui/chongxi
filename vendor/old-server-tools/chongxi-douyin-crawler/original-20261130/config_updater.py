# -*- coding: utf-8 -*-
"""
配置更新工具
用于根据 settings.py 更新 config/base_config.py
"""

import os
import re


def update_config_from_settings(keyword: str, post_count: int, comments_per_post: int, 
                                window_width: int, window_height: int,
                                get_comments: bool = True, get_sub_comments: bool = True,
                                backup: bool = True):
    """
    根据 settings.py 的配置更新 config/base_config.py
    
    :param keyword: 搜索关键词
    :param post_count: 帖子数量
    :param comments_per_post: 每个帖子的评论数量
    :param window_width: 浏览器窗口宽度
    :param window_height: 浏览器窗口高度
    :param get_comments: 是否获取评论
    :param get_sub_comments: 是否获取二级评论
    :param backup: 是否备份原始配置
    :return: 是否更新成功
    """
    config_file = "config/base_config.py"
    
    try:
        with open(config_file, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # 备份原始配置
        if backup:
            backup_file = "config/base_config.py.backup"
            if not os.path.exists(backup_file):
                with open(backup_file, 'w', encoding='utf-8') as f:
                    f.write(content)
                print("✓ 已备份原始配置文件")
        
        # 更新关键词
        content = re.sub(
            r'KEYWORDS = "[^"]*"',
            f'KEYWORDS = "{keyword}"',
            content
        )
        
        # 更新帖子数量
        if 'CRAWLER_MAX_NOTES_COUNT' in content:
            content = re.sub(
                r'CRAWLER_MAX_NOTES_COUNT = \d+',
                f'CRAWLER_MAX_NOTES_COUNT = {post_count}',
                content
            )
        else:
            content = content.replace(
                '# 爬取视频/帖子的数量控制',
                f'# 爬取视频/帖子的数量控制\nCRAWLER_MAX_NOTES_COUNT = {post_count}'
            )
        
        # 更新每个帖子的评论数量
        if 'CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES' in content:
            content = re.sub(
                r'CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = \d+',
                f'CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = {comments_per_post}',
                content
            )
        else:
            content = content.replace(
                '# 爬取一级评论的数量控制(单视频/帖子)',
                f'# 爬取一级评论的数量控制(单视频/帖子)\nCRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = {comments_per_post}'
            )
        
        # 确保评论功能开启/关闭
        content = re.sub(
            r'ENABLE_GET_COMMENTS = \w+',
            f'ENABLE_GET_COMMENTS = {get_comments}',
            content
        )
        
        # 确保二级评论开启/关闭
        content = re.sub(
            r'ENABLE_GET_SUB_COMMENTS = \w+',
            f'ENABLE_GET_SUB_COMMENTS = {get_sub_comments}',
            content
        )
        
        # 设置浏览器窗口大小
        if 'BROWSER_VIEWPORT_WIDTH' not in content:
            content = content.replace(
                '# 浏览器启动超时时间（秒）',
                f'# 浏览器窗口大小\nBROWSER_VIEWPORT_WIDTH = {window_width}\nBROWSER_VIEWPORT_HEIGHT = {window_height}\n\n# 浏览器启动超时时间（秒）'
            )
        else:
            content = re.sub(
                r'BROWSER_VIEWPORT_WIDTH = \d+',
                f'BROWSER_VIEWPORT_WIDTH = {window_width}',
                content
            )
            content = re.sub(
                r'BROWSER_VIEWPORT_HEIGHT = \d+',
                f'BROWSER_VIEWPORT_HEIGHT = {window_height}',
                content
            )
        
        # 确保缓存类型配置存在
        if 'CACHE_TYPE_MEMORY' not in content:
            content = content.replace(
                '# 爬取间隔时间\nCRAWLER_MAX_SLEEP_SEC = 2',
                '# 爬取间隔时间\nCRAWLER_MAX_SLEEP_SEC = 2\n\n# 缓存类型配置\nCACHE_TYPE_REDIS = "redis"\nCACHE_TYPE_MEMORY = "memory"\nCACHE_TYPE = CACHE_TYPE_MEMORY  # 默认使用内存缓存'
            )
        
        with open(config_file, 'w', encoding='utf-8') as f:
            f.write(content)
        
        return True
    except Exception as e:
        print(f"✗ 更新配置失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def restore_config():
    """恢复原始配置"""
    config_file = "config/base_config.py"
    backup_file = "config/base_config.py.backup"
    
    if os.path.exists(backup_file):
        try:
            with open(backup_file, 'r', encoding='utf-8') as f:
                content = f.read()
            
            # 确保恢复的配置也包含缓存配置（如果备份文件没有）
            if 'CACHE_TYPE_MEMORY' not in content:
                # 在 from .dy_config import * 之前添加缓存配置
                if 'from .dy_config import *' in content:
                    content = content.replace(
                        'from .dy_config import *',
                        '# 缓存类型配置\nCACHE_TYPE_REDIS = "redis"\nCACHE_TYPE_MEMORY = "memory"\nCACHE_TYPE = CACHE_TYPE_MEMORY  # 默认使用内存缓存\n\nfrom .dy_config import *'
                    )
                elif 'CRAWLER_MAX_SLEEP_SEC = 2' in content:
                    # 如果找不到 from .dy_config import *，在 CRAWLER_MAX_SLEEP_SEC 后添加
                    content = re.sub(
                        r'(CRAWLER_MAX_SLEEP_SEC = 2\n)',
                        r'\1\n# 缓存类型配置\nCACHE_TYPE_REDIS = "redis"\nCACHE_TYPE_MEMORY = "memory"\nCACHE_TYPE = CACHE_TYPE_MEMORY  # 默认使用内存缓存\n',
                        content
                    )
            
            # 确保恢复的配置也包含浏览器窗口大小配置（如果备份文件没有）
            if 'BROWSER_VIEWPORT_WIDTH' not in content:
                if '# 浏览器启动超时时间（秒）' in content:
                    content = content.replace(
                        '# 浏览器启动超时时间（秒）',
                        '# 浏览器窗口大小\nBROWSER_VIEWPORT_WIDTH = 1200\nBROWSER_VIEWPORT_HEIGHT = 800\n\n# 浏览器启动超时时间（秒）'
                    )
            
            with open(config_file, 'w', encoding='utf-8') as f:
                f.write(content)
            print("✓ 已恢复原始配置")
            return True
        except Exception as e:
            print(f"✗ 恢复配置失败: {e}")
            import traceback
            traceback.print_exc()
            return False
    return False

