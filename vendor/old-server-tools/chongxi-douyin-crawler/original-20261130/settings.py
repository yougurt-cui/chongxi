# -*- coding: utf-8 -*-
"""
简单配置文件 - 小白也能轻松使用
所有配置都在这里，直接修改下面的值即可
"""

# ==================== 模式切换 ====================
# 注意：此配置已不再使用
# test_crawler.py 会自动使用测试配置（TEST_*）
# main.py 会自动使用正式配置（PROD_*）
# 两者互不干扰，可以同时使用
# 保留此变量是为了兼容性，可以忽略
TEST_MODE = False

# ==================== 测试模式配置 ====================
# 这些配置只在 TEST_MODE = True 时使用

# 搜索关键词（想搜什么就填什么）
TEST_KEYWORD = "鱼肉"

# 要爬取多少个帖子（测试用5个就够了）
TEST_POST_COUNT = 5

# 每个帖子最多爬取多少条评论（测试用50条就够了）
TEST_COMMENTS_PER_POST = 5

# 是否获取评论（True=获取，False=不获取）
TEST_GET_COMMENTS = True

# 是否获取二级评论（True=获取，False=不获取）
TEST_GET_SUB_COMMENTS = True

# ==================== 正式模式配置 ====================
# 这些配置只在 TEST_MODE = False 时使用

# 搜索关键词（想搜什么就填什么）
PROD_KEYWORD = "猫咪软便"

# 要爬取多少个帖子（正式用50个）
PROD_POST_COUNT = 50

# 每个帖子最多爬取多少条评论（正式用1000条）
PROD_COMMENTS_PER_POST = 300

# 是否获取评论（True=获取，False=不获取）
PROD_GET_COMMENTS = True

# 是否获取二级评论（True=获取，False=不获取）
PROD_GET_SUB_COMMENTS = True

# ==================== 通用设置（测试和正式都使用）====================

# 浏览器窗口大小（适合笔记本，如果屏幕小可以改小）
WINDOW_WIDTH = 1400   # 窗口宽度
WINDOW_HEIGHT = 900   # 窗口高度

# 登录方式（qrcode=扫码登录，phone=手机号登录，cookie=Cookie登录）
LOGIN_TYPE = "qrcode"

# 数据保存格式（仅支持CSV）
SAVE_FORMAT = "csv"

# 是否无头模式（True=不显示浏览器，False=显示浏览器）
HEADLESS = False

# ==================== 自动选择配置（不要修改这里）====================
# 根据 TEST_MODE 自动选择使用测试配置还是正式配置

if TEST_MODE:
    KEYWORD = TEST_KEYWORD
    POST_COUNT = TEST_POST_COUNT
    COMMENTS_PER_POST = TEST_COMMENTS_PER_POST
    GET_COMMENTS = TEST_GET_COMMENTS
    GET_SUB_COMMENTS = TEST_GET_SUB_COMMENTS
else:
    KEYWORD = PROD_KEYWORD
    POST_COUNT = PROD_POST_COUNT
    COMMENTS_PER_POST = PROD_COMMENTS_PER_POST
    GET_COMMENTS = PROD_GET_COMMENTS
    GET_SUB_COMMENTS = PROD_GET_SUB_COMMENTS

