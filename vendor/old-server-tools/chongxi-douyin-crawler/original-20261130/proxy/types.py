# -*- coding: utf-8 -*-

import time
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class ProviderNameEnum(Enum):
    KUAI_DAILI_PROVIDER: str = "kuaidaili"
    WANDOU_HTTP_PROVIDER: str = "wandouhttp"


class IpInfoModel(BaseModel):
    """Unified IP model"""

    ip: str = Field(title="ip")
    port: int = Field(title="端口")
    user: str = Field(title="IP代理认证的用户名")
    protocol: str = Field(default="https://", title="代理IP的协议")
    password: str = Field(title="IP代理认证用户的密码")
    expired_time_ts: Optional[int] = Field(default=None, title="IP 过期时间")

    def is_expired(self, buffer_seconds: int = 30) -> bool:
        """
        检测代理IP是否已过期
        Args:
            buffer_seconds: 缓冲时间（秒），提前多少秒认为已过期，避免临界时间请求失败
        Returns:
            bool: True表示已过期或即将过期，False表示仍然有效
        """
        if self.expired_time_ts is None:
            return False
        current_ts = int(time.time())
        return current_ts >= (self.expired_time_ts - buffer_seconds)
