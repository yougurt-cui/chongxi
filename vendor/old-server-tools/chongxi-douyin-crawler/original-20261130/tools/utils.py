# -*- coding: utf-8 -*-

import argparse
import logging

from .time_util import *


def init_loging_config():
    level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(name)s %(levelname)s (%(filename)s:%(lineno)d) - %(message)s",
        datefmt='%Y-%m-%d %H:%M:%S'
    )
    _logger = logging.getLogger("MediaCrawler")
    _logger.setLevel(level)

    # 关闭 httpx 的 INFO 日志
    logging.getLogger("httpx").setLevel(logging.WARNING)

    return _logger


logger = init_loging_config()

def str2bool(v):
    if isinstance(v, bool):
        return v
    if v.lower() in ('yes', 'true', 't', 'y', '1'):
        return True
    elif v.lower() in ('no', 'false', 'f', 'n', '0'):
        return False
    else:
        raise argparse.ArgumentTypeError('Boolean value expected.')


def convert_cookies(cookies: list) -> tuple:
    """
    将cookie列表转换为cookie字符串和字典
    
    Args:
        cookies: cookie列表，格式为 [{"name": "key", "value": "value"}, ...]
        
    Returns:
        tuple: (cookie_str, cookie_dict)
            - cookie_str: cookie字符串，格式为"key1=value1; key2=value2"
            - cookie_dict: cookie字典，格式为{"key1": "value1", "key2": "value2"}
    """
    cookie_dict = {}
    cookie_pairs = []
    
    for cookie in cookies:
        name = cookie.get("name", "")
        value = cookie.get("value", "")
        if name and value:
            cookie_dict[name] = value
            cookie_pairs.append(f"{name}={value}")
    
    cookie_str = "; ".join(cookie_pairs)
    return cookie_str, cookie_dict


def convert_str_cookie_to_dict(cookie_str: str) -> dict:
    """
    将cookie字符串转换为字典
    
    Args:
        cookie_str: cookie字符串，格式为"key1=value1; key2=value2"
        
    Returns:
        dict: cookie字典，格式为{"key1": "value1", "key2": "value2"}
    """
    cookie_dict = {}
    if not cookie_str:
        return cookie_dict
    
    for item in cookie_str.split(";"):
        item = item.strip()
        if "=" in item:
            key, value = item.split("=", 1)
            cookie_dict[key.strip()] = value.strip()
    
    return cookie_dict


async def find_login_qrcode(page, selector: str) -> str:
    """
    从页面中找到登录二维码并返回base64编码的图片
    
    Args:
        page: Playwright页面对象
        selector: 二维码图片的选择器
        
    Returns:
        str: base64编码的二维码图片，如果未找到则返回空字符串
    """
    try:
        # 等待二维码元素出现
        await page.wait_for_selector(selector, timeout=10000)
        # 获取二维码图片的base64编码
        base64_img = await page.locator(selector).get_attribute("src")
        if base64_img and base64_img.startswith("data:image"):
            return base64_img
        # 如果不是base64，尝试获取图片并转换为base64
        element = page.locator(selector)
        if await element.count() > 0:
            screenshot = await element.screenshot()
            import base64
            base64_img = base64.b64encode(screenshot).decode('utf-8')
            return f"data:image/png;base64,{base64_img}"
    except Exception as e:
        logger.warning(f"[find_login_qrcode] 查找二维码失败: {e}")
    return ""


def show_qrcode(base64_img: str):
    """
    显示二维码图片
    
    Args:
        base64_img: base64编码的二维码图片
    """
    try:
        import base64
        from io import BytesIO
        from PIL import Image
        
        # 解析base64图片
        if base64_img.startswith("data:image"):
            base64_img = base64_img.split(",")[1]
        
        img_data = base64.b64decode(base64_img)
        img = Image.open(BytesIO(img_data))
        
        # 显示图片
        img.show()
        logger.info("[show_qrcode] 二维码已显示，请使用抖音APP扫码登录")
    except Exception as e:
        logger.warning(f"[show_qrcode] 显示二维码失败: {e}")
        logger.info("[show_qrcode] 请在浏览器中查看二维码并扫码登录")


# 创建一个utils对象，用于导出logger和其他工具函数
class Utils:
    def __init__(self):
        self.logger = logger
        # 从time_util导入的函数
        from .time_util import (
            get_current_date, get_current_time, get_current_timestamp,
            get_time_str_from_unix_time, get_date_str_from_unix_time,
            get_current_datetime
        )
        self.get_current_date = get_current_date
        self.get_current_time = get_current_time
        self.get_current_timestamp = get_current_timestamp
        self.get_time_str_from_unix_time = get_time_str_from_unix_time
        self.get_date_str_from_unix_time = get_date_str_from_unix_time
        self.get_current_datetime = get_current_datetime
        # Cookie转换函数
        self.convert_cookies = convert_cookies
        self.convert_str_cookie_to_dict = convert_str_cookie_to_dict
        # 二维码相关函数
        self.find_login_qrcode = find_login_qrcode
        self.show_qrcode = show_qrcode


utils = Utils()
