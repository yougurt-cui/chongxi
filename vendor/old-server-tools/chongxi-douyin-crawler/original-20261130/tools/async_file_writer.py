# -*- coding: utf-8 -*-

import asyncio
import csv
import json
import os
import pathlib
from typing import Dict, List
import aiofiles
import config
from tools.utils import utils
from var import data_save_mode_var

class AsyncFileWriter:
    # 类级别的共享时间戳，确保同一次程序运行中所有实例使用相同的时间戳
    # 这样同一次运行中的所有数据会保存到同一个文件
    # 下次运行程序时会生成新的时间戳，保存到新文件
    _shared_timestamp = None
    
    def __init__(self, platform: str, crawler_type: str):
        self.lock = asyncio.Lock()
        self.platform = platform
        self.crawler_type = crawler_type
        
        # 如果是第一次创建实例，生成共享时间戳
        if AsyncFileWriter._shared_timestamp is None:
            AsyncFileWriter._shared_timestamp = utils.get_current_datetime()
        
        # 缓存文件路径，避免重复计算
        self._file_path_cache = {}

    def _get_file_path(self, file_type: str, item_type: str) -> str:
        # 使用缓存键
        cache_key = f"{file_type}_{item_type}"
        
        # 如果缓存中有，直接返回
        if cache_key in self._file_path_cache:
            return self._file_path_cache[cache_key]
        
        # 获取数据保存模式（test 或 prod），默认为 prod
        try:
            save_mode = data_save_mode_var.get()
        except LookupError:
            save_mode = "prod"
        # 根据模式添加子目录：test 保存到 test/，prod 保存到 prod/
        base_path = f"data/{self.platform}/{file_type}/{save_mode}"
        pathlib.Path(base_path).mkdir(parents=True, exist_ok=True)
        # 使用类级别的共享时间戳，确保同一次运行中所有数据保存到同一个文件
        # 下次运行程序时会生成新的时间戳，保存到新文件
        file_name = f"{self.crawler_type}_{item_type}_{AsyncFileWriter._shared_timestamp}.{file_type}"
        file_path = f"{base_path}/{file_name}"
        
        # 缓存文件路径
        self._file_path_cache[cache_key] = file_path
        return file_path

    async def write_to_csv(self, item: Dict, item_type: str):
        file_path = self._get_file_path('csv', item_type)
        async with self.lock:
            file_exists = os.path.exists(file_path)
            async with aiofiles.open(file_path, 'a', newline='', encoding='utf-8-sig') as f:
                writer = csv.DictWriter(f, fieldnames=item.keys())
                if not file_exists or await f.tell() == 0:
                    await writer.writeheader()
                await writer.writerow(item)

    async def write_single_item_to_json(self, item: Dict, item_type: str):
        file_path = self._get_file_path('json', item_type)
        async with self.lock:
            existing_data = []
            if os.path.exists(file_path) and os.path.getsize(file_path) > 0:
                async with aiofiles.open(file_path, 'r', encoding='utf-8') as f:
                    try:
                        content = await f.read()
                        if content:
                            existing_data = json.loads(content)
                        if not isinstance(existing_data, list):
                            existing_data = [existing_data]
                    except json.JSONDecodeError:
                        existing_data = []

            existing_data.append(item)

            async with aiofiles.open(file_path, 'w', encoding='utf-8') as f:
                await f.write(json.dumps(existing_data, ensure_ascii=False, indent=4))
