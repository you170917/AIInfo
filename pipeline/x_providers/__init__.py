"""X（Twitter）只读数据源 Provider 抽象。

MVP 最低预算方案：第三方按量只读 API（third_party）。未配置前 x_provider.type=none，
所有 x_account 源保持 enabled: false，管线照常运行。
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from pipeline.models import RawItem

if TYPE_CHECKING:
    from pipeline.adapters.base import RunContext
    from pipeline.config import SourceConfig, XProviderConfig


class XProvider(ABC):
    @abstractmethod
    def fetch_account(
        self, source: "SourceConfig", since_id: str | None, ctx: "RunContext"
    ) -> tuple[list[RawItem], str | None]:
        """返回 (新推文列表, 新的 since_id)。失败抛异常，由适配器捕获。"""


class NotConfiguredProvider(XProvider):
    def fetch_account(self, source, since_id, ctx):
        raise RuntimeError("X Provider 未配置")


def get_provider(cfg: "XProviderConfig") -> XProvider:
    ptype = (cfg.type or "none").lower()
    if ptype in ("", "none"):
        return NotConfiguredProvider()
    if ptype == "third_party":
        from pipeline.x_providers.third_party import ThirdPartyXProvider

        return ThirdPartyXProvider()
    if ptype == "rsshub":
        from pipeline.x_providers.third_party import RssHubXProvider

        return RssHubXProvider()
    if ptype == "socialdata":
        from pipeline.x_providers.socialdata import SocialDataProvider

        return SocialDataProvider()
    if ptype == "twittrapi":
        from pipeline.x_providers.twittrapi import TwittrApiProvider

        return TwittrApiProvider()
    if ptype == "xfeedapi":
        from pipeline.x_providers.xfeedapi import XFeedApiProvider

        return XFeedApiProvider()
    raise RuntimeError(f"未知的 x_provider.type={ptype!r}")


def x_provider_available(cfg: "XProviderConfig") -> bool:
    ptype = (cfg.type or "none").lower()
    if ptype in ("", "none"):
        return False
    if ptype == "twittrapi":
        return bool(os.environ.get("TWITTRAPI_API_KEY", "").strip())
    if ptype == "xfeedapi":
        return bool(os.environ.get("XFEEDAPI_API_KEY", "").strip())
    if ptype == "socialdata":
        return bool(os.environ.get("SOCIALDATA_API_KEY", "").strip())
    if ptype in ("third_party", "rsshub"):
        return bool(os.environ.get("X_PROVIDER_BASE", "").strip())
    return False
