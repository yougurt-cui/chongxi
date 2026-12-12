from typing import List, Dict
import time

import config
from tools import utils
from tools.time_util import get_date_str_from_unix_time
from var import source_keyword_var

from ._store_impl import *
from .douyin_store_media import *

_aweme_info_cache: Dict[str, Dict] = {}


class DouyinStoreFactory:
    STORES = {
        "csv": DouyinCsvStoreImplement,
    }

    @staticmethod
    def create_store() -> AbstractStore:
        store_class = DouyinStoreFactory.STORES.get(config.SAVE_DATA_OPTION)
        if not store_class:
            raise ValueError("[DouyinStoreFactory.create_store] Invalid save option, only supported csv")
        return store_class()


def _extract_note_image_list(aweme_detail: Dict) -> List[str]:
    images_res: List[str] = []
    images: List[Dict] = aweme_detail.get("images", [])

    if not images:
        return []

    for image in images:
        image_url_list = image.get("url_list", [])
        if image_url_list:
            images_res.append(image_url_list[-1])

    return images_res


def _extract_comment_image_list(comment_item: Dict) -> List[str]:
    images_res: List[str] = []
    image_list: List[Dict] = comment_item.get("image_list", [])

    if not image_list:
        return []

    for image in image_list:
        image_url_list = image.get("origin_url", {}).get("url_list", [])
        if image_url_list and len(image_url_list) > 1:
            images_res.append(image_url_list[1])

    return images_res


def _extract_content_cover_url(aweme_detail: Dict) -> str:
    res_cover_url = ""
    video_item = aweme_detail.get("video", {})
    raw_cover_url_list = (video_item.get("raw_cover", {}) or video_item.get("origin_cover", {})).get("url_list", [])
    if raw_cover_url_list and len(raw_cover_url_list) > 1:
        res_cover_url = raw_cover_url_list[1]
    return res_cover_url


def _extract_video_download_url(aweme_detail: Dict) -> str:
    video_item = aweme_detail.get("video", {})
    url_h264_list = video_item.get("play_addr_h264", {}).get("url_list", [])
    url_256_list = video_item.get("play_addr_256", {}).get("url_list", [])
    url_list = video_item.get("play_addr", {}).get("url_list", [])
    actual_url_list = url_h264_list or url_256_list or url_list
    if not actual_url_list or len(actual_url_list) < 2:
        return ""
    return actual_url_list[-1]


def _extract_music_download_url(aweme_detail: Dict) -> str:
    music_item = aweme_detail.get("music", {})
    play_url = music_item.get("play_url", {})
    music_url = play_url.get("uri", "")
    return music_url


async def update_douyin_aweme(aweme_item: Dict):
    aweme_id = aweme_item.get("aweme_id")
    user_info = aweme_item.get("author", {})
    interact_info = aweme_item.get("statistics", {})
    save_content_item = {
        "aweme_id": aweme_id,
        "aweme_type": str(aweme_item.get("aweme_type")),
        "title": aweme_item.get("desc", ""),
        "desc": aweme_item.get("desc", ""),
        "create_time": aweme_item.get("create_time"),
        "user_id": user_info.get("uid"),
        "sec_uid": user_info.get("sec_uid"),
        "short_user_id": user_info.get("short_id"),
        "user_unique_id": user_info.get("unique_id"),
        "user_signature": user_info.get("signature"),
        "nickname": user_info.get("nickname"),
        "avatar": user_info.get("avatar_thumb", {}).get("url_list", [""])[0],
        "liked_count": str(interact_info.get("digg_count")),
        "collected_count": str(interact_info.get("collect_count")),
        "comment_count": str(interact_info.get("comment_count")),
        "share_count": str(interact_info.get("share_count")),
        "ip_location": aweme_item.get("ip_label", ""),
        "last_modify_ts": utils.get_current_timestamp(),
        "aweme_url": f"https://www.douyin.com/video/{aweme_id}",
        "cover_url": _extract_content_cover_url(aweme_item),
        "video_download_url": _extract_video_download_url(aweme_item),
        "music_download_url": _extract_music_download_url(aweme_item),
        "note_download_url": ",".join(_extract_note_image_list(aweme_item)),
        "source_keyword": source_keyword_var.get(),
    }
    _aweme_info_cache[aweme_id] = {
        "title": save_content_item.get("title", ""),
        "desc": save_content_item.get("desc", ""),
        "liked_count": save_content_item.get("liked_count", "0"),
        "source_keyword": save_content_item.get("source_keyword", ""),
    }
    utils.logger.info(f"[store.douyin.update_douyin_aweme] douyin aweme id:{aweme_id}, title:{save_content_item.get('title')}")
    await DouyinStoreFactory.create_store().store_content(content_item=save_content_item)


async def batch_update_dy_aweme_comments(aweme_id: str, comments: List[Dict]):
    """
    批量更新评论数据
    :param aweme_id: 帖子ID
    :param comments: 评论列表
    """
    if not comments:
        utils.logger.debug(f"[store.douyin.batch_update_dy_aweme_comments] aweme_id: {aweme_id}, comments为空，跳过保存")
        return
    
    utils.logger.info(f"[store.douyin.batch_update_dy_aweme_comments] aweme_id: {aweme_id}, 开始保存 {len(comments)} 条评论")
    saved_count = 0
    for comment_item in comments:
        try:
            # 检查评论数据是否有效
            comment_text = comment_item.get("text", "") or comment_item.get("content", "")
            comment_id = comment_item.get("cid", "")
            if not comment_id:
                utils.logger.warning(f"[store.douyin.batch_update_dy_aweme_comments] aweme_id: {aweme_id}, 评论数据缺少cid，跳过: {comment_item}")
                continue
            
            await update_dy_aweme_comment(aweme_id, comment_item)
            saved_count += 1
        except Exception as e:
            utils.logger.error(f"[store.douyin.batch_update_dy_aweme_comments] aweme_id: {aweme_id}, 保存评论时出错: {e}, comment_item: {comment_item}")
    
    utils.logger.info(f"[store.douyin.batch_update_dy_aweme_comments] aweme_id: {aweme_id}, 成功保存 {saved_count}/{len(comments)} 条评论")


async def update_dy_aweme_comment(aweme_id: str, comment_item: Dict):
    comment_aweme_id = comment_item.get("aweme_id")
    if aweme_id != comment_aweme_id:
        utils.logger.error(f"[store.douyin.update_dy_aweme_comment] comment_aweme_id: {comment_aweme_id} != aweme_id: {aweme_id}")
        return
    user_info = comment_item.get("user", {})
    comment_id = comment_item.get("cid")
    parent_comment_id = comment_item.get("reply_id", "0")
    avatar_info = (user_info.get("avatar_medium", {}) or user_info.get("avatar_300x300", {}) or user_info.get("avatar_168x168", {}) or user_info.get("avatar_thumb", {}) or {})
    
    aweme_info = _aweme_info_cache.get(aweme_id, {})
    
    if config.SAVE_DATA_OPTION == "csv":
        create_time = comment_item.get("create_time", "")
        if create_time:
            try:
                if int(create_time) > 1000000000000:
                    create_time = int(create_time) / 1000
                comment_time_str = time.strftime('%Y-%m-%d', time.localtime(int(create_time)))
            except (ValueError, TypeError, OSError):
                comment_time_str = ""
        else:
            comment_time_str = ""
        
        # 获取评论内容，确保不为空
        comment_text = comment_item.get("text", "")
        if not comment_text:
            comment_text = comment_item.get("content", "")  # 尝试其他可能的字段名
        
        save_comment_item = {
            "aweme_id": aweme_id,
            "标题": aweme_info.get("title", ""),
            "内容": aweme_info.get("desc", ""),
            "帖子点赞量": aweme_info.get("liked_count", "0"),
            "评论": comment_text,
            "评论时间": comment_time_str,
            "检索词": aweme_info.get("source_keyword", ""),
            "评论IP地址": comment_item.get("ip_label", ""),
        }
        # 用于日志输出的评论内容
        log_comment_content = comment_text
    else:
        # 获取评论内容，确保不为空
        comment_text = comment_item.get("text", "")
        if not comment_text:
            comment_text = comment_item.get("content", "")  # 尝试其他可能的字段名
        
        save_comment_item = {
            "comment_id": comment_id,
            "create_time": comment_item.get("create_time"),
            "ip_location": comment_item.get("ip_label", ""),
            "aweme_id": aweme_id,
            "content": comment_text,
            "user_id": user_info.get("uid"),
            "sec_uid": user_info.get("sec_uid"),
            "short_user_id": user_info.get("short_id"),
            "user_unique_id": user_info.get("unique_id"),
            "user_signature": user_info.get("signature"),
            "nickname": user_info.get("nickname"),
            "avatar": avatar_info.get("url_list", [""])[0],
            "sub_comment_count": str(comment_item.get("reply_comment_total", 0)),
            "like_count": (comment_item.get("digg_count") if comment_item.get("digg_count") else 0),
            "last_modify_ts": utils.get_current_timestamp(),
            "parent_comment_id": parent_comment_id,
            "pictures": ",".join(_extract_comment_image_list(comment_item)),
            "aweme_title": aweme_info.get("title", ""),
            "aweme_desc": aweme_info.get("desc", ""),
            "aweme_liked_count": aweme_info.get("liked_count", "0"),
            "source_keyword": aweme_info.get("source_keyword", ""),
        }
        # 用于日志输出的评论内容
        log_comment_content = comment_text
    
    # 修复日志输出：根据保存格式使用正确的字段名
    utils.logger.info(f"[store.douyin.update_dy_aweme_comment] douyin aweme comment: {comment_id}, aweme_id: {aweme_id}, content: {log_comment_content[:50] if log_comment_content else '(empty)'}")

    await DouyinStoreFactory.create_store().store_comment(comment_item=save_comment_item)


async def save_creator(user_id: str, creator: Dict):
    user_info = creator.get("user", {})
    gender_map = {0: "未知", 1: "男", 2: "女"}
    avatar_uri = user_info.get("avatar_300x300", {}).get("uri")
    local_db_item = {
        "user_id": user_id,
        "nickname": user_info.get("nickname"),
        "gender": gender_map.get(user_info.get("gender"), "未知"),
        "avatar": f"https://p3-pc.douyinpic.com/img/{avatar_uri}" + r"~c5_300x300.jpeg?from=2956013662",
        "desc": user_info.get("signature"),
        "ip_location": user_info.get("ip_location"),
        "follows": user_info.get("following_count", 0),
        "fans": user_info.get("max_follower_count", 0),
        "interaction": user_info.get("total_favorited", 0),
        "videos_count": user_info.get("aweme_count", 0),
        "last_modify_ts": utils.get_current_timestamp(),
    }
    utils.logger.info(f"[store.douyin.save_creator] creator:{local_db_item}")
    await DouyinStoreFactory.create_store().store_creator(local_db_item)


async def update_dy_aweme_image(aweme_id, pic_content, extension_file_name):
    await DouYinImage().store_image({"aweme_id": aweme_id, "pic_content": pic_content, "extension_file_name": extension_file_name})


async def update_dy_aweme_video(aweme_id, video_content, extension_file_name):
    await DouYinVideo().store_video({"aweme_id": aweme_id, "video_content": video_content, "extension_file_name": extension_file_name})
