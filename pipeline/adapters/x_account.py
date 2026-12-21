from __future__ import annotations

from pipeline.adapters.base import BaseAdapter, RunContext
from pipeline.config import SourceConfig
from pipeline.models import FetchResult, RawItem, SourceState
from pipeline.x_providers import get_provider


class XAccountAdapter(BaseAdapter):
    type_name = "x_account"

    def fetch(self, source: SourceConfig, state: SourceState, ctx: RunContext) -> FetchResult:
        x_cfg = ctx.x_provider_config
        provider = get_provider(x_cfg)
        since_id = state.last_external_id

        # 简易预算闸门：单轮请求数上限（按每个账号 1 次请求计）
        used = int(state.extra.get("_requests_this_run_hint") or 0)
        if used >= x_cfg.max_requests_per_run:
            return FetchResult(state=state, errors=["已达 max_requests_per_run 预算上限，本轮跳过"])

        try:
            items, newest_id = provider.fetch_account(source, since_id, ctx)
        except Exception as exc:
            return FetchResult(state=state, errors=[f"X 采集失败: {type(exc).__name__}: {exc}"])

        # 可选：账号过滤（排除回复/转推）
        flt = source.filter or {}
        if flt.get("exclude_replies") or flt.get("exclude_retweets"):
            filtered: list[RawItem] = []
            for it in items:
                text = it.content_text.lstrip()
                if flt.get("exclude_retweets") and text.startswith("RT @"):
                    continue
                if flt.get("exclude_replies") and text.startswith("@"):
                    continue
                filtered.append(it)
            items = filtered

        new_state = state.model_copy(deep=True)
        if newest_id:
            new_state.last_external_id = str(newest_id)
        if items:
            published = [it.published_at for it in items if it.published_at]
            if published:
                newest_dt = max(published)
                if new_state.last_published_at is None or newest_dt > new_state.last_published_at:
                    new_state.last_published_at = newest_dt
        return FetchResult(items=items[: source.max_items_per_run], state=new_state)
