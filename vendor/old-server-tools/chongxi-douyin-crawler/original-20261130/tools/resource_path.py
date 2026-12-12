# -*- coding: utf-8 -*-
"""
资源文件路径工具
"""

import os
from pathlib import Path


def resource_path(relative_path: str) -> str:
    """
    获取资源文件的绝对路径
    
    Args:
        relative_path: 相对路径，如 'libs/douyin.js'
        
    Returns:
        资源文件的绝对路径
    """
    # 使用项目根目录
    base_path = Path(__file__).parent.parent.absolute()
    return os.path.join(base_path, relative_path)

