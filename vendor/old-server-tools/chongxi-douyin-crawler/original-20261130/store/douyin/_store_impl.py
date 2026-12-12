import asyncio
import json
import os
import pathlib
from typing import Dict

import config
from base.base_crawler import AbstractStore
from tools import utils
from tools.async_file_writer import AsyncFileWriter
from var import crawler_type_var


class DouyinCsvStoreImplement(AbstractStore):
    def __init__(self):
        self.file_writer = AsyncFileWriter(
            crawler_type=crawler_type_var.get(),
            platform="douyin"
        )

    async def store_content(self, content_item: Dict):
        await self.file_writer.write_to_csv(
            item=content_item,
            item_type="contents"
        )

    async def store_comment(self, comment_item: Dict):
        await self.file_writer.write_to_csv(
            item=comment_item,
            item_type="comments"
        )

    async def store_creator(self, creator: Dict):
        await self.file_writer.write_to_csv(
            item=creator,
            item_type="creators"
        )
