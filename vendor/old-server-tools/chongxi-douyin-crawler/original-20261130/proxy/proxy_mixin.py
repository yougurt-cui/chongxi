# -*- coding: utf-8 -*-

from typing import TYPE_CHECKING, Optional

from tools import utils

if TYPE_CHECKING:
    from proxy.proxy_ip_pool import ProxyIpPool


class ProxyRefreshMixin:
    """
    代理自动刷新 Mixin 类

    使用方法：
    1. 让 client 类继承此 Mixin
    2. 在 client 的 __init__ 中调用 init_proxy_pool(proxy_ip_pool)
    3. 在每次 request 方法调用前调用 await _refresh_proxy_if_expired()

    要求：
    - client 类必须有 self.proxy 属性来存储当前代理URL
    """

    _proxy_ip_pool: Optional["ProxyIpPool"] = None

    def init_proxy_pool(self, proxy_ip_pool: Optional["ProxyIpPool"]) -> None:
        """
        初始化代理池引用
        Args:
            proxy_ip_pool: 代理IP池实例
        """
        self._proxy_ip_pool = proxy_ip_pool

    async def _refresh_proxy_if_expired(self) -> None:
        """
        检测代理是否过期，如果过期则自动刷新
        每次发起请求前调用此方法来确保代理有效
        """
        if self._proxy_ip_pool is None:
            return

        if self._proxy_ip_pool.is_current_proxy_expired():
            utils.logger.info(
                f"[{self.__class__.__name__}._refresh_proxy_if_expired] Proxy expired, refreshing..."
            )
            new_proxy = await self._proxy_ip_pool.get_or_refresh_proxy()
            # 更新 httpx 代理URL
            if new_proxy.user and new_proxy.password:
                self.proxy = f"http://{new_proxy.user}:{new_proxy.password}@{new_proxy.ip}:{new_proxy.port}"
            else:
                self.proxy = f"http://{new_proxy.ip}:{new_proxy.port}"
            utils.logger.info(
                f"[{self.__class__.__name__}._refresh_proxy_if_expired] New proxy: {new_proxy.ip}:{new_proxy.port}"
            )
