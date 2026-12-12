# -*- coding: utf-8 -*-
"""
抖音关键词批量爬取调度器
- 从 MySQL 读取关键词（同小红书词库）
- 分批执行，逐词采集
- 记录进度 + 逐词统计（帖子数/评论数），支持断点续传
- 完成后发送飞书通知（含逐词统计明细表）

用法:
  python3 douyin_batch.py                           # 跑下一批（默认读 douyin_keywords.txt，不存在则读 MySQL）
  python3 douyin_batch.py --status                  # 查看进度+统计
  python3 douyin_batch.py --reset                   # 重置进度+统计
  python3 douyin_batch.py --batch-size 5            # 指定每批数量
  python3 douyin_batch.py --max-minutes 60          # 最长运行60分钟后自动停止
  python3 douyin_batch.py --clear-cache-every 5     # 每5个词清理登录缓存（默认5）
  python3 douyin_batch.py --clear-cache-every 0     # 不清理缓存
  python3 douyin_batch.py --keywords-file my_words.txt  # 指定关键词文件
"""

import argparse
import asyncio
import csv
import glob
import json
import os
import sys
import time
import traceback
from datetime import datetime
from typing import Dict, List, Set, Optional, Tuple

# ==================== 配置 ====================

# MySQL
MYSQL_CONFIG = {
    "host": "127.0.0.1",
    "port": 3306,
    "user": "root",
    "password": "cuixufen123",
    "database": "csv_labeling",
}

# 关键词文件（优先级高于 MySQL）
KEYWORDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "douyin_keywords.txt")

# 每批关键词数量
BATCH_SIZE = 10

# 每个关键词爬取的帖子数
POSTS_PER_KEYWORD = 10

# 每个帖子的评论数
COMMENTS_PER_POST = 200

# 最长运行时间（分钟），None 表示无限制
MAX_MINUTES = None

# 每 N 个关键词清理一次登录缓存（0 表示不清理）
CLEAR_CACHE_EVERY_N = 5

# 进度文件（写入workspace避免沙箱拦截）
_WORKSPACE = os.path.dirname(os.path.abspath(__file__))
PROGRESS_FILE = os.path.join(_WORKSPACE, "douyin_batch_done.json")

# 逐词统计文件
STATS_FILE = os.path.join(_WORKSPACE, "douyin_batch_stats.json")

# 飞书通知 Webhook
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/51b6ba90-a91b-43db-8e57-ac59e640ae3e"

# CSV 输出目录
CSV_DIR = "data/douyin/csv/prod"

# ==================== 工具函数 ====================


def load_keywords_from_file(filepath: str) -> List[str]:
    """从文本文件读取关键词（每行一个，忽略空行和 # 注释行）"""
    if not os.path.exists(filepath):
        return []
    keywords = []
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                keywords.append(line)
    return keywords


def load_keywords_from_mysql() -> List[str]:
    """从 MySQL 读取全部关键词"""
    try:
        import mysql.connector
        conn = mysql.connector.connect(**MYSQL_CONFIG)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT brand, product_name "
            "FROM catfood_ingredient_ocr_parsed "
            "WHERE brand IS NOT NULL AND brand != '' "
            "  AND product_name IS NOT NULL AND product_name != '' "
            "ORDER BY brand, product_name"
        )
        rows = cursor.fetchall()
        keywords = [f"{r[0]} {r[1]}" for r in rows]
        cursor.close()
        conn.close()
        return keywords
    except Exception as e:
        print(f"[ERROR] 读取 MySQL 失败: {e}")
        traceback.print_exc()
        return []


def load_all_keywords(keywords_file: str = None) -> List[str]:
    """加载关键词：优先从文件读取，不存在时回退到 MySQL"""
    if keywords_file and os.path.exists(keywords_file):
        keywords = load_keywords_from_file(keywords_file)
        if keywords:
            print(f"✓ 从关键词文件读取到 {len(keywords)} 个关键词")
            return keywords
    print("正在从 MySQL 读取关键词...")
    return load_keywords_from_mysql()


def load_progress() -> Set[str]:
    """加载已完成的关键词集合"""
    if os.path.exists(PROGRESS_FILE):
        try:
            with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_progress(done_keywords: Set[str]):
    """保存进度"""
    os.makedirs(os.path.dirname(PROGRESS_FILE), exist_ok=True)
    with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(done_keywords)), f, ensure_ascii=False, indent=2)


def load_stats() -> Dict:
    """加载逐词统计数据"""
    if os.path.exists(STATS_FILE):
        try:
            with open(STATS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_stats(stats: Dict):
    """保存逐词统计"""
    with open(STATS_FILE, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)


def get_next_batch(keywords: List[str], done: Set[str], batch_size: int) -> List[str]:
    """从未完成的关键词中取下一批"""
    remaining = [kw for kw in keywords if kw not in done]
    return remaining[:batch_size]


def count_csv_lines(filepath: str) -> int:
    """统计 CSV 文件的数据行数（不含表头）

    注意：必须用 csv 模块按「记录」计数，不能按物理行数统计。
    评论/标题内容里可能含换行符，会被 CSV 写成带引号的多行字段，
    物理行数会远大于实际记录数（曾出现 1910 条评论被统计成 5977 条）。
    """
    if not os.path.exists(filepath):
        return 0
    try:
        with open(filepath, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            total = sum(1 for _ in reader)
        return max(0, total - 1)  # 减去表头
    except Exception:
        return 0


def get_csv_snapshot(item_type: str) -> Tuple[Optional[str], int]:
    """
    获取最新 CSV 文件的路径和当前数据行数。
    item_type: "contents"（帖子）或 "comments"（评论）
    返回 (filepath, line_count)，若无文件则 (None, 0)
    """
    pattern = os.path.join(CSV_DIR, f"search_{item_type}_*.csv")
    files = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    if not files:
        return None, 0
    path = files[0]
    return path, count_csv_lines(path)


def build_stats_table(keyword_stats_list: List[Dict]) -> str:
    """生成飞书 markdown 格式的逐词统计明细表"""
    if not keyword_stats_list:
        return ""

    lines = ["\n**关键词采集明细**\n"]
    lines.append("| 关键词 | 帖子数 | 评论数 | 耗时 |")
    lines.append("|--------|--------|--------|------|")
    for s in keyword_stats_list:
        kw = s.get("keyword", "?")
        # 截断过长关键词
        kw_display = kw if len(kw) <= 18 else kw[:16] + ".."
        posts = s.get("posts", 0)
        comments = s.get("comments", 0)
        duration = s.get("duration_min", 0)
        status = s.get("status", "ok")
        icon = "✓" if status == "ok" else "✗"
        lines.append(f"| {icon} {kw_display} | {posts} | {comments} | {duration:.1f}分 |")
    return "\n".join(lines)


def send_feishu_notification(title: str, content: str):
    """发送飞书通知"""
    try:
        import urllib.request
        msg = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": "blue",
                },
                "elements": [
                    {"tag": "markdown", "content": content},
                    {
                        "tag": "note",
                        "elements": [
                            {
                                "tag": "plain_text",
                                "content": f"抖音批量爬虫 · {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                            }
                        ],
                    },
                ],
            },
        }
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            FEISHU_WEBHOOK,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        urllib.request.urlopen(req, timeout=10)
        print("[通知] 飞书消息已发送")
    except Exception as e:
        print(f"[通知] 飞书发送失败: {e}")


# ==================== 缓存清理 ====================


def clear_browser_cache():
    """清理浏览器登录缓存（cdp_dy_user_data_dir）"""
    import shutil

    cache_dir = os.path.join(os.getcwd(), "browser_data", "cdp_dy_user_data_dir")
    if not os.path.exists(cache_dir):
        print("🧹 缓存目录不存在，无需清理")
        return

    try:
        shutil.rmtree(cache_dir)
        print(f"🧹 已清理浏览器登录缓存: {cache_dir}")
    except Exception as e:
        print(f"⚠️ 清理缓存失败: {e}")
        # 尝试强制删除
        try:
            import subprocess
            subprocess.run(["rm", "-rf", cache_dir], timeout=10)
            print(f"🧹 已强制清理缓存: {cache_dir}")
        except Exception as e2:
            print(f"⚠️ 强制清理也失败: {e2}")


# ==================== 爬虫核心 ====================


async def run_single_keyword(keyword: str):
    """运行单个关键词的采集"""
    import config
    from config_updater import update_config_from_settings
    from media_platform.douyin import DouYinCrawler
    from var import data_save_mode_var

    print(f"\n{'='*60}")
    print(f"当前关键词: {keyword}")
    print(f"{'='*60}\n")

    # 更新配置（沙箱环境可能写文件失败，忽略即可，后面会直接设内存值）
    try:
        update_config_from_settings(
            keyword=keyword,
            post_count=POSTS_PER_KEYWORD,
            comments_per_post=COMMENTS_PER_POST,
            window_width=1400,
            window_height=900,
            get_comments=True,
            get_sub_comments=True,
            backup=False,
        )
    except PermissionError:
        pass  # 沙箱限制，跳过文件写入，继续用内存配置

    # 重新加载配置模块
    if "config" in sys.modules:
        import importlib
        importlib.reload(sys.modules["config"])
    import config

    # 应用运行时配置
    config.KEYWORDS = keyword
    config.CRAWLER_MAX_NOTES_COUNT = POSTS_PER_KEYWORD
    config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = COMMENTS_PER_POST
    config.ENABLE_GET_COMMENTS = True
    config.ENABLE_GET_SUB_COMMENTS = True
    config.SAVE_DATA_OPTION = "csv"
    config.HEADLESS = False
    config.ENABLE_CDP_MODE = True
    config.CDP_HEADLESS = False
    config.LOGIN_TYPE = "qrcode"
    data_save_mode_var.set("prod")

    print(f"当前配置:")
    print(f"  关键词: {keyword}")
    print(f"  每词帖子: {POSTS_PER_KEYWORD}")
    print(f"  每帖评论: {COMMENTS_PER_POST}")
    print(f"  保存格式: CSV")
    print(f"  CDP 模式: 开启")
    print()

    crawler = DouYinCrawler()
    try:
        await crawler.start()
    except Exception as e:
        print(f"[ERROR] 爬虫异常: {e}")
        traceback.print_exc()
        raise
    finally:
        # 清理
        try:
            if crawler.cdp_manager:
                await crawler.cdp_manager.cleanup(force=True)
        except Exception:
            pass


# ==================== 命令行 ====================


def cmd_status(keywords: List[str], done: Set[str]):
    """查看进度 + 逐词统计"""
    stats = load_stats()
    total = len(keywords)
    done_count = len(done)
    remaining = [kw for kw in keywords if kw not in done]

    print(f"\n{'='*60}")
    print(f"抖音批量爬虫进度")
    print(f"{'='*60}")
    print(f"总关键词: {total}")
    print(f"已完成:   {done_count}")
    print(f"剩余:     {total - done_count}")
    if total > 0:
        print(f"进度:     {done_count/total*100:.1f}%")

    # 汇总统计
    if stats:
        total_posts = sum(s.get("posts", 0) for s in stats.values())
        total_comments = sum(s.get("comments", 0) for s in stats.values())
        total_duration = sum(s.get("duration_min", 0) for s in stats.values())
        print(f"累计帖子: {total_posts}")
        print(f"累计评论: {total_comments}")
        print(f"累计耗时: {total_duration:.1f} 分钟")

    print(f"{'='*60}")

    # 逐词明细
    if stats:
        print(f"\n📊 逐词采集统计 ({len(stats)} 个):")
        print(f"{'关键词':<24s} {'帖子':>5s} {'评论':>6s} {'耗时':>6s} {'状态':>4s}")
        print("-" * 52)
        for kw in sorted(stats.keys()):
            s = stats[kw]
            kw_display = kw[:22] + ".." if len(kw) > 22 else kw
            posts = s.get("posts", 0)
            comments = s.get("comments", 0)
            duration = s.get("duration_min", 0)
            status = s.get("status", "ok")
            icon = "✓" if status == "ok" else "✗"
            print(f"{kw_display:<24s} {posts:>5d} {comments:>6d} {duration:>5.1f}分 {icon:>3s}")
        print()

    # 待采集列表
    if done:
        print(f"已完成 ({len(done)} 个，最近5个):")
        done_list = sorted(done)
        for kw in done_list[-5:]:
            s = stats.get(kw, {})
            posts = s.get("posts", "?")
            comments = s.get("comments", "?")
            print(f"  ✓ {kw} (帖子{posts}, 评论{comments})")
    if remaining:
        print(f"\n待采集 ({len(remaining)} 个，前10):")
        for kw in remaining[:10]:
            print(f"  ○ {kw}")
        if len(remaining) > 10:
            print(f"  ... 还有 {len(remaining) - 10} 个")
    print()


def cmd_reset():
    """重置进度和统计"""
    reset_items = []
    if os.path.exists(PROGRESS_FILE):
        os.remove(PROGRESS_FILE)
        reset_items.append("进度文件")
    if os.path.exists(STATS_FILE):
        os.remove(STATS_FILE)
        reset_items.append("统计文件")
    if reset_items:
        print(f"✓ 已重置: {', '.join(reset_items)}")
    else:
        print("无需重置（文件均不存在）")


def cmd_run(batch_size: int, max_minutes: int = None, keywords_file: str = None,
            clear_cache_every: int = 0):
    """运行下一批（逐词采集，每词保存进度+统计），max_minutes 为最长运行时间"""
    # 加载关键词
    keywords = load_all_keywords(keywords_file)
    if not keywords:
        print("[ERROR] 无法读取关键词，退出")
        sys.exit(1)
    print(f"✓ 读取到 {len(keywords)} 个关键词")

    # 加载进度和统计
    done = load_progress()
    stats = load_stats()
    print(f"✓ 已完成 {len(done)} 个关键词")

    # 获取下一批
    batch = get_next_batch(keywords, done, batch_size)
    if not batch:
        print("\n🎉 所有关键词已采集完毕！")

        # 汇总统计
        total_posts = sum(s.get("posts", 0) for s in stats.values())
        total_comments = sum(s.get("comments", 0) for s in stats.values())
        total_duration = sum(s.get("duration_min", 0) for s in stats.values())
        summary = (
            f"**总关键词**: {len(keywords)}\n"
            f"**累计帖子**: {total_posts}\n"
            f"**累计评论**: {total_comments}\n"
            f"**累计耗时**: {total_duration:.1f} 分钟\n"
            f"**状态**: 全部采集完毕 🎉\n"
        )
        send_feishu_notification("🎉 抖音批量爬虫 - 全部完成", summary)
        return

    print(f"\n本批将逐词采集 {len(batch)} 个关键词:")
    for i, kw in enumerate(batch, 1):
        print(f"  {i}. {kw}")

    # 初始化 CSV 快照基线（取最新 CSV 的当前行数）
    prev_content_path, prev_content_count = get_csv_snapshot("contents")
    prev_comment_path, prev_comment_count = get_csv_snapshot("comments")
    print(f"\n📸 CSV 基线快照: 帖子={prev_content_count}, 评论={prev_comment_count}")

    # 逐词采集
    batch_start_time = time.time()
    success_count = 0
    fail_count = 0
    consecutive_crash_count = 0  # 连续闪退计数器
    keyword_since_clear = 0      # 缓存清理以来的关键词计数
    batch_stats = []  # 本批每个词的统计

    for i, kw in enumerate(batch, 1):
        # 检查是否超时
        if max_minutes and (time.time() - batch_start_time) >= max_minutes * 60:
            elapsed_min = (time.time() - batch_start_time) / 60
            print(f"\n⏰ 已达到最长运行时间限制 ({elapsed_min:.1f} 分钟)，停止采集")
            print(f"  本批已完成: {success_count} 成功 / {fail_count} 失败")
            print(f"  总进度: {len(done)}/{len(keywords)} ({len(done)/len(keywords)*100:.1f}%)")
            print(f"  剩余: {len(remaining)}/{len(keywords)} 个待下次继续")
            # 发送超时通知
            send_feishu_notification(
                "⏰ 抖音批量爬虫 - 时间限制停止",
                f"**运行时长**: {elapsed_min:.1f} 分钟（已达上限）\n"
                f"**本批完成**: {success_count} 成功 / {fail_count} 失败\n"
                f"**总进度**: {len(done)}/{len(keywords)} ({len(done)/len(keywords)*100:.1f}%)\n"
                f"**剩余**: {len(remaining)}/{len(keywords)} 个\n"
                f"**待下次继续**",
            )
            return

        print(f"\n{'#'*60}")
        print(f"# [{i}/{len(batch)}] 开始采集: {kw}")
        print(f"# 当前快照基线 - 帖子:{prev_content_count} 评论:{prev_comment_count}")
        print(f"{'#'*60}")

        kw_start = time.time()
        kw_status = "ok"

        try:
            asyncio.run(run_single_keyword(kw))
            kw_elapsed = time.time() - kw_start

            # 统计本词增量
            cur_content_path, cur_content_count = get_csv_snapshot("contents")
            cur_comment_path, cur_comment_count = get_csv_snapshot("comments")

            # 处理文件切换情况（新文件创建时路径不同）
            content_delta = cur_content_count - prev_content_count if cur_content_path == prev_content_path else cur_content_count
            comment_delta = cur_comment_count - prev_comment_count if cur_comment_path == prev_comment_path else cur_comment_count

            # 容错：如果 delta 异常大（超过理论值），可能是文件切换导致，用新文件的全量
            if content_delta > POSTS_PER_KEYWORD * 2:
                content_delta = cur_content_count
            if comment_delta > POSTS_PER_KEYWORD * COMMENTS_PER_POST * 2:
                comment_delta = cur_comment_count

            print(f"\n  📊 {kw}: +{content_delta} 帖, +{comment_delta} 评论, {kw_elapsed/60:.1f}分")

            # 保存逐词统计
            stats[kw] = {
                "posts": content_delta,
                "comments": comment_delta,
                "duration_min": round(kw_elapsed / 60, 1),
                "status": "ok",
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            save_stats(stats)

            # 标记完成
            done.add(kw)
            save_progress(done)
            success_count += 1

            batch_stats.append({
                "keyword": kw,
                "posts": content_delta,
                "comments": comment_delta,
                "duration_min": round(kw_elapsed / 60, 1),
                "status": "ok",
            })

            # 成功则重置闪退计数器
            consecutive_crash_count = 0

            # 更新快照基线
            prev_content_path = cur_content_path
            prev_content_count = cur_content_count
            prev_comment_path = cur_comment_path
            prev_comment_count = cur_comment_count

            print(f"  ✓ [{i}/{len(batch)}] {kw} 完成！总进度: {len(done)}/{len(keywords)} ({len(done)/len(keywords)*100:.1f}%)")

            # 缓存清理：每 N 个关键词清理一次登录缓存
            if clear_cache_every > 0:
                keyword_since_clear += 1
                if keyword_since_clear >= clear_cache_every:
                    print(f"\n🧹 已采集 {keyword_since_clear} 个关键词，清理登录缓存...")
                    clear_browser_cache()
                    keyword_since_clear = 0

        except Exception as e:
            kw_elapsed = time.time() - kw_start
            fail_count += 1
            kw_status = "fail"
            error_msg = str(e)

            # 判断是否为浏览器闪退类错误
            crash_keywords = [
                "Execution context was destroyed",
                "Browser closed unexpectedly",
                "Target closed",
                "Connection closed",
                "Connection refused",
                "ws connection closed",
                "Protocol error",
                "CDP浏览器启动失败",
                "浏览器在",
                "秒内未能启动",
                "connect ECONNREFUSED",
                "browser has been closed",
                "no such window",
                "Target page, context or browser has been closed",
            ]
            is_crash = any(kw in error_msg for kw in crash_keywords)
            if is_crash:
                consecutive_crash_count += 1
                print(f"  ⚠️ 检测到浏览器闪退，连续闪退次数: {consecutive_crash_count}/3")
            else:
                consecutive_crash_count = 0  # 非闪退错误，重置计数

            # 连续闪退3次，熔断
            if consecutive_crash_count >= 3:
                remaining = [kw2 for kw2 in keywords if kw2 not in done]
                crash_msg = (
                    f"**连续 {consecutive_crash_count} 次浏览器闪退，触发熔断保护** ⛔\n\n"
                    f"**最后一个关键词**: {kw}\n"
                    f"**最后一次错误**: {error_msg[:200]}\n"
                    f"**本批完成**: {success_count} 成功 / {fail_count} 失败\n"
                    f"**总进度**: {len(done)}/{len(keywords)} ({len(done)/len(keywords)*100:.1f}%)\n"
                    f"**剩余**: {len(remaining)} 个\n"
                    f"**建议**: 检查 Chrome 是否可用、CDP 端口是否被占用、是否需要重新登录抖音"
                )
                send_feishu_notification("🛑 抖音爬虫熔断 - 连续闪退", crash_msg)
                print(f"\n{'='*60}")
                print(f"🛑 连续 {consecutive_crash_count} 次浏览器闪退，触发熔断保护！")
                print(f"   已发送飞书通知，任务已停止。")
                print(f"{'='*60}")
                return

            print(f"\n  ✗ [{i}/{len(batch)}] {kw} 失败: {e}")
            print(f"  耗时: {kw_elapsed/60:.1f} 分钟")
            traceback.print_exc()

            # 失败也记录（但不标记为已完成）
            stats[kw] = {
                "posts": 0,
                "comments": 0,
                "duration_min": round(kw_elapsed / 60, 1),
                "status": "fail",
                "error": str(e)[:200],
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            save_stats(stats)
            save_progress(done)  # 已完成的不丢失

            batch_stats.append({
                "keyword": kw,
                "posts": 0,
                "comments": 0,
                "duration_min": round(kw_elapsed / 60, 1),
                "status": "fail",
            })

            # 失败后重新同步快照（文件内容可能已变化）
            prev_content_path, prev_content_count = get_csv_snapshot("contents")
            prev_comment_path, prev_comment_count = get_csv_snapshot("comments")

    # ==================== 批次汇总 ====================
    elapsed = time.time() - batch_start_time
    remaining = [kw for kw in keywords if kw not in done]

    # 本批汇总
    batch_posts = sum(s["posts"] for s in batch_stats)
    batch_comments = sum(s["comments"] for s in batch_stats)

    # 全量汇总
    total_posts = sum(s.get("posts", 0) for s in stats.values())
    total_comments = sum(s.get("comments", 0) for s in stats.values())

    print(f"\n{'='*60}")
    print(f"本批完成！总耗时 {elapsed/60:.1f} 分钟")
    print(f"  成功: {success_count}  /  失败: {fail_count}")
    print(f"  本批帖子: {batch_posts}  /  本批评论: {batch_comments}")
    print(f"  累计帖子: {total_posts}  /  累计评论: {total_comments}")
    print(f"  总进度: {len(done)}/{len(keywords)} ({len(done)/len(keywords)*100:.1f}%)")
    print(f"  剩余:   {len(remaining)} 个")
    print(f"{'='*60}")

    # 飞书通知（含逐词明细表）
    status_icon = "✅" if fail_count == 0 else "⚠️"
    batch_name = ", ".join(batch[:3]) + ("..." if len(batch) > 3 else "")

    # 构建 markdown 内容
    markdown_parts = [
        f"**本批关键词** ({len(batch)} 个): {batch_name}",
        f"**成功**: {success_count}  /  **失败**: {fail_count}",
        f"**耗时**: {elapsed/60:.1f} 分钟",
        f"**本批帖子**: {batch_posts}  /  **本批评论**: {batch_comments}",
        f"**累计帖子**: {total_posts}  /  **累计评论**: {total_comments}",
        f"**进度**: {len(done)}/{len(keywords)} ({len(done)/len(keywords)*100:.1f}%)",
        f"**剩余**: {len(remaining)} 个",
        f"**配置**: 每词{POSTS_PER_KEYWORD}帖, 每帖{COMMENTS_PER_POST}评论",
    ]

    # 追加逐词明细表
    stats_table = build_stats_table(batch_stats)
    if stats_table:
        markdown_parts.append(stats_table)

    send_feishu_notification(
        f"{status_icon} 抖音批量爬虫 - 批次完成",
        "\n".join(markdown_parts),
    )


# ==================== 入口 ====================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="抖音关键词批量爬取调度器")
    parser.add_argument("--status", action="store_true", help="查看进度+统计")
    parser.add_argument("--reset", action="store_true", help="重置进度+统计")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE, help=f"每批关键词数量（默认{BATCH_SIZE}）")
    parser.add_argument("--max-minutes", type=int, default=None, help="最长运行时间（分钟），超时后自动停止并保存进度")
    parser.add_argument("--clear-cache-every", type=int, default=CLEAR_CACHE_EVERY_N,
                        help=f"每 N 个关键词清理一次登录缓存（默认{CLEAR_CACHE_EVERY_N}，0=不清理）")
    parser.add_argument("--keywords-file", type=str, default=KEYWORDS_FILE, help="关键词文件路径（每行一个，优先级高于MySQL）")
    args = parser.parse_args()

    if args.reset:
        cmd_reset()
        sys.exit(0)

    if args.status:
        keywords = load_all_keywords(args.keywords_file)
        done = load_progress()
        cmd_status(keywords, done)
        sys.exit(0)

    # 默认：跑下一批
    cmd_run(args.batch_size, args.max_minutes, args.keywords_file, args.clear_cache_every)
