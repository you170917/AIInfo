"""TwittrAPI（https://www.twittrapi.com）X/Twitter 只读 Provider。

计费与限制（2026-12 文档）：
- 基础 $0.0001/次调用；试验额度 $0.50（7 天），速率 3 请求/秒；
- /search 需要首次充值后才可用，因此这里使用可 trial 调用的批量时间线接口：
  GET /user/tweets/for/users?userIds=<逗号分隔数字ID>&count=20&format=simple
  按用户计费（每个用户 1 次调用），一次请求最多 20 个用户；
- 用户 ID 预先解析后写在 sources.yaml 的 options.user_id（缺失时可回退 by/username 查询并缓存到内存，不写回配置）。
- 无 since_id 参数，因此返回后按 since_time + 各源 seen_ids（由 run._fetch_x_batch 维护）过滤增量。
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from pipeline.adapters.base import parse_datetime
from pipeline.images import filter_relevant_images
from pipeline.models import RawItem, utcnow
from pipeline.x_providers import XProvider

if TYPE_CHECKING:
    from pipeline.adapters.base import RunContext
    from pipeline.config import SourceConfig

DEFAULT_BASE = "https://api.twittrapi.com"


class TwittrApiProvider(XProvider):
    supports_batch = True

    def fetch_account(self, source, since_id, ctx):  # 单账号路径由批量路径代替
        return [], since_id

    def _headers(self) -> dict[str, str]:
        key = os.environ.get("TWITTRAPI_API_KEY", "").strip()
        return {"X-API-KEY": key, "Accept": "application/json"}

    def _get(self, ctx: "RunContext", url: str, params: dict) -> "object":
        """带 429/5xx/409 退避重试的 GET（3 req/s 限制）。"""
        import httpx

        last_resp = None
        for attempt in range(4):
            try:
                resp = ctx.client.get(url, params=params, headers=self._headers(), timeout=45.0)
            except httpx.HTTPError:
                time.sleep(0.5 * (attempt + 1))
                continue
            last_resp = resp
            if resp.status_code == 429:
                time.sleep(0.5 * (2**attempt))
                continue
            if resp.status_code in (409, 500, 502, 503, 504):
                time.sleep(1.0 * (attempt + 1))
                continue
            return resp
        return last_resp

    def _resolve_user_id(self, ctx: "RunContext", base: str, handle: str) -> str | None:
        resp = self._get(ctx, f"{base}/user/by/username/{handle}", {"format": "simple"})
        if resp is None or resp.status_code != 200:
            return None
        try:
            data = (resp.json() or {}).get("data") or {}
        except ValueError:
            return None
        uid = data.get("id")
        return str(uid) if uid else None

    def fetch_many(
        self, sources: list["SourceConfig"], since_time: int, ctx: "RunContext"
    ) -> tuple[list[RawItem], list[str]]:
        key = os.environ.get("TWITTRAPI_API_KEY", "").strip()
        if not key:
            return [], ["缺少环境变量 TWITTRAPI_API_KEY"]
        base = (os.environ.get("TWITTRAPI_BASE") or DEFAULT_BASE).rstrip("/")
        x_cfg = ctx.x_provider_config
        count_per_user = max(5, min(100, int(getattr(x_cfg, "count_per_user", 20) or 20)))
        pace = float(getattr(x_cfg, "min_request_interval_sec", 0.4) or 0.4)

        items: list[RawItem] = []
        errors: list[str] = []
        requests_used = 0
        max_requests = max(1, int(x_cfg.max_requests_per_run or 3))
        max_tweets = max(1, int(x_cfg.max_tweets_per_run or 80))

        # 1) 解析数字 user_id（优先用配置里预先写好的 options.user_id）
        ready: list[tuple["SourceConfig", str]] = []
        for src in sources:
            uid = str((src.options or {}).get("user_id") or "").strip()
            if not uid and src.handle:
                uid = self._resolve_user_id(ctx, base, src.handle) or ""
                if uid:
                    time.sleep(pace)
                else:
                    # 查询失败不一定是 handle 不存在，可能是限流/临时错误；继续尝试其他账号
                    errors.append(f"@{src.handle} 无法解析 user_id（handle 可能已更改或临时失败）")
                    requests_used += 1
                    if requests_used >= max_requests:
                        break
                    continue
            if uid:
                ready.append((src, uid))

        # 2) 按 20 个用户一组批量抓取最新推文
        for start in range(0, len(ready), 20):
            chunk = ready[start : start + 20]
            if requests_used >= max_requests or len(items) >= max_tweets:
                break
            id_to_source = {uid: src for src, uid in chunk}
            params = {
                "userIds": ",".join(uid for _, uid in chunk),
                "count": str(count_per_user),
                "format": "simple",
            }
            resp = self._get(ctx, f"{base}/user/tweets/for/users", params)
            requests_used += 1
            if resp is None:
                errors.append("TwittrAPI 请求失败（网络错误）")
                continue
            if resp.status_code == 401:
                errors.append("TwittrAPI API Key 无效（401）")
                break
            if resp.status_code == 402:
                errors.append("TwittrAPI 余额/试用额度不足（402）")
                break
            if resp.status_code == 429:
                errors.append("TwittrAPI 触发速率限制（429，未扣费）")
                continue
            if resp.status_code != 200:
                msg = ""
                try:
                    msg = str((resp.json() or {}).get("error") or "")
                except Exception:
                    msg = resp.text[:120]
                errors.append(f"TwittrAPI HTTP {resp.status_code}: {msg[:120]}")
                continue

            try:
                payload = resp.json() or {}
            except ValueError:
                errors.append("TwittrAPI 返回非 JSON")
                continue
            tweets = payload.get("data") or []
            for t in tweets:
                if len(items) >= max_tweets:
                    break
                if not isinstance(t, dict):
                    continue
                author = t.get("author") or {}
                src = id_to_source.get(str(author.get("id") or ""))
                if src is None:
                    continue
                tweet_id = str(t.get("id") or "")
                text = str(t.get("text") or "").strip()
                if not tweet_id or not text:
                    continue
                flt = src.filter or {}
                exclude_replies = flt.get("exclude_replies", True)
                exclude_retweets = flt.get("exclude_retweets", True)
                if exclude_retweets and (t.get("retweetOf") or text.startswith("RT @")):
                    continue
                if exclude_replies and t.get("replyTo"):
                    continue
                created = parse_datetime(t.get("createdAt"))
                if created and since_time and created.timestamp() < since_time - 60:
                    continue
                counts = t.get("counts") or {}
                username = str(author.get("username") or src.handle or "")
                url = str(t.get("url") or f"https://x.com/{username}/status/{tweet_id}")
                expanded = [str(u) for u in (t.get("urls") or []) if isinstance(u, str) and u]
                image_candidates: list[tuple[str, str]] = []
                for media in t.get("media") or []:
                    if not isinstance(media, dict):
                        continue
                    mtype = str(media.get("type") or "").lower()
                    u = ""
                    if mtype == "photo":
                        u = str(media.get("url") or "")
                    else:
                        u = str(media.get("previewUrl") or "")
                    if u:
                        alt = str(media.get("altText") or "")
                        image_candidates.append((u, f"{text} {alt}"))
                article = t.get("article")
                if isinstance(article, dict) and article.get("coverImageUrl"):
                    image_candidates.append(
                        (
                            str(article["coverImageUrl"]),
                            f"{text} {article.get('title') or ''} {article.get('previewText') or ''}",
                        )
                    )
                quoted = t.get("quoted")
                if isinstance(quoted, dict):
                    quoted_text = str(quoted.get("text") or "")
                    for media in quoted.get("media") or []:
                        if isinstance(media, dict):
                            u = (
                                media.get("url")
                                if str(media.get("type") or "").lower() == "photo"
                                else media.get("previewUrl")
                            )
                            if u:
                                alt = str(media.get("altText") or "")
                                image_candidates.append((str(u), f"{text} {quoted_text} {alt}"))
                opts = src.options or {}
                policy = str(opts.get("image_policy") or "ai")
                allow_release = (
                    policy.lower() == "always"
                    or bool(opts.get("release_images"))
                    or int(src.tier if src.tier is not None else 2) == 0
                )
                images = filter_relevant_images(
                    image_candidates,
                    item_text=text,
                    policy=policy,
                    allow_visual=False,
                    allow_release=allow_release,
                )
                items.append(
                    RawItem(
                        source_id=src.id,
                        source_type=src.type,
                        external_id=tweet_id,
                        url=url,
                        title=text.splitlines()[0][:140],
                        author=f"@{username}" if username else None,
                        published_at=created,
                        fetched_at=utcnow(),
                        content_text=text,
                        images=images,
                        metrics={
                            "likes": int(counts.get("likes") or 0),
                            "retweets": int(counts.get("retweets") or 0),
                            "replies": int(counts.get("replies") or 0),
                        },
                        extra={"expanded_urls": expanded, "is_pinned": bool(t.get("isPinned"))},
                    )
                )

            if start + 20 < len(ready):
                time.sleep(pace)

        return items, errors
