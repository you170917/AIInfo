"""XFeedAPI（https://xfeedapi.com）X/Twitter 只读 Provider。

计费与限制（2026-12 官网文档）：
- $1 = 100,000 credits；用户时间线（`/twitter/user/tweets`、`/twitter/user/tweet_timeline`）
  12 credits/条推文，非空请求最低 30 credits；4xx/5xx 与空结果不计费（付费档每天前 30 次
  非搜索空请求免费，超出后 25 credits/次；试用档每天 5 次免费空请求）；缓存命中半价；
- 支持 `sinceTime` 服务端增量（不会像 `last_tweets` 那样把置顶推文也计费返回）；
- 每个账号 1 次请求（无批量接口），按 `min_request_interval_sec` 串行限速：
  试用档 0.2 QPS（约 5.1s/次，1 并发），充值 $10 Starter 后 4 QPS（约 0.3s/次）；
- 响应头 `X-Credits-Used` / `X-Credits-Remaining` 写入 ctx.fetch_stats 便于核对余额；
- 鉴权 header `X-API-Key`，环境变量 `XFEEDAPI_API_KEY`。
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

DEFAULT_BASE = "https://api.xfeedapi.com"
ENDPOINT = "/twitter/user/tweets"


class XFeedApiProvider(XProvider):
    supports_batch = True
    # 让 run._fetch_x_batch 按每个账号的 last_published_at 分别计算 sinceTime（按条计费，避免重复拉旧推）
    per_source_since_time = True

    def __init__(self) -> None:
        # 单账号级错误（404/该账号请求失败等），由 run._fetch_x_batch 只记到对应信源；
        # fetch_many 返回的 errors 列表保留给全局错误（401/402/429/缺少密钥）。
        self.errors_by_source: dict[str, list[str]] = {}

    def fetch_account(self, source, since_id, ctx):  # 单账号路径由批量路径代替
        return [], since_id

    def _headers(self) -> dict[str, str]:
        key = os.environ.get("XFEEDAPI_API_KEY", "").strip()
        return {"X-API-Key": key, "Accept": "application/json"}

    def _get(self, ctx: "RunContext", url: str, params: dict) -> "object | None":
        """带 429（遵守 Retry-After）/5xx/网络错误退避重试的 GET。"""
        import httpx

        last_resp = None
        for attempt in range(4):
            try:
                resp = ctx.client.get(url, params=params, headers=self._headers(), timeout=45.0)
            except httpx.HTTPError:
                time.sleep(min(6.0, 1.0 * (attempt + 1)))
                continue
            last_resp = resp
            if resp.status_code == 429:
                try:
                    wait = float(resp.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                if wait <= 0:
                    wait = min(15.0, 2.0 ** attempt + 1.0)
                time.sleep(min(wait, 30.0))
                continue
            if resp.status_code in (500, 502, 503, 504):
                time.sleep(min(6.0, 1.5 * (attempt + 1)))
                continue
            return resp
        return last_resp

    @staticmethod
    def _record_headers(ctx: "RunContext", resp: "object") -> None:
        headers = getattr(resp, "headers", None) or {}
        stats = ctx.fetch_stats
        stats["xfeedapi_requests"] = int(stats.get("xfeedapi_requests", 0)) + 1
        used = headers.get("X-Credits-Used") or headers.get("x-credits-used")
        remaining = headers.get("X-Credits-Remaining") or headers.get("x-credits-remaining")
        try:
            if used is not None:
                stats["xfeedapi_credits_used"] = int(stats.get("xfeedapi_credits_used", 0)) + int(used)
            if remaining is not None:
                stats["xfeedapi_credits_remaining"] = int(remaining)
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _media_candidates(tweet: dict, item_text: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for media in tweet.get("media") or []:
            if not isinstance(media, dict):
                continue
            mtype = str(media.get("type") or "").lower()
            if mtype == "photo":
                u = str(media.get("url") or "")
            else:
                # 视频/GIF：url 为封面图（amplify_video_thumb / 缩略图）
                u = str(media.get("url") or media.get("previewUrl") or "")
            if u:
                alt = str(media.get("altText") or media.get("extAltText") or "")
                out.append((u, f"{item_text} {alt}"))
        return out

    @staticmethod
    def _expanded_urls(tweet: dict) -> list[str]:
        expanded: list[str] = []
        for u in tweet.get("urls") or []:
            if isinstance(u, dict):
                val = u.get("expandedUrl") or u.get("expanded_url")
            else:
                val = u
            if isinstance(val, str) and val and val not in expanded:
                expanded.append(val)
        return expanded

    def _to_raw_item(self, t: dict, src: "SourceConfig") -> "RawItem | None":
        if not isinstance(t, dict):
            return None
        tweet_id = str(t.get("id") or "")
        text = str(t.get("text") or "").strip()
        if not tweet_id or not text:
            return None
        flt = src.filter or {}
        exclude_replies = flt.get("exclude_replies", True)
        exclude_retweets = flt.get("exclude_retweets", True)
        if exclude_retweets and (t.get("isRetweet") or t.get("retweeted_tweet") or text.startswith("RT @")):
            return None
        if exclude_replies and (t.get("isReply") or str(t.get("postType") or "").lower() == "reply"):
            return None
        created = parse_datetime(t.get("createdAt"))
        author = t.get("author") or {}
        username = str(author.get("userName") or src.handle or "").lstrip("@")
        url = str(t.get("url") or t.get("twitterUrl") or f"https://x.com/{username}/status/{tweet_id}")

        image_candidates = self._media_candidates(t, text)
        quoted = t.get("quoted_tweet")
        if isinstance(quoted, dict):
            quoted_text = str(quoted.get("text") or "")
            image_candidates.extend(self._media_candidates(quoted, f"{text} {quoted_text}"))
        retweeted = t.get("retweeted_tweet")
        if isinstance(retweeted, dict):
            retweeted_text = str(retweeted.get("text") or "")
            image_candidates.extend(self._media_candidates(retweeted, f"{text} {retweeted_text}"))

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
        expanded = self._expanded_urls(t)
        return RawItem(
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
                "likes": int(t.get("likeCount") or 0),
                "retweets": int(t.get("retweetCount") or 0),
                "replies": int(t.get("replyCount") or 0),
            },
            extra={"expanded_urls": expanded, "is_pinned": bool(t.get("isPinned"))},
        )

    def fetch_many(
        self,
        sources: list["SourceConfig"],
        since_time: "int | dict[str, int]",
        ctx: "RunContext",
    ) -> tuple[list[RawItem], list[str]]:
        key = os.environ.get("XFEEDAPI_API_KEY", "").strip()
        if not key:
            return [], ["缺少环境变量 XFEEDAPI_API_KEY"]
        base = (os.environ.get("XFEEDAPI_BASE") or DEFAULT_BASE).rstrip("/")
        x_cfg = ctx.x_provider_config
        pace = max(0.0, float(getattr(x_cfg, "min_request_interval_sec", 0.5) or 0.0))
        max_requests = max(1, int(x_cfg.max_requests_per_run or 32))
        max_tweets = max(1, int(x_cfg.max_tweets_per_run or 200))
        since_map = since_time if isinstance(since_time, dict) else {}
        fallback_since = int(since_time) if isinstance(since_time, (int, float)) else 0

        items: list[RawItem] = []
        errors: list[str] = []
        self.errors_by_source = {}
        requests_used = 0
        last_call = 0.0
        seen_ids: set[str] = set()

        def source_error(source_id: str, msg: str) -> None:
            self.errors_by_source.setdefault(source_id, []).append(msg)

        for src in sources:
            if requests_used >= max_requests or len(items) >= max_tweets:
                break
            uid = str((src.options or {}).get("user_id") or "").strip().lstrip("@")
            if not uid and src.handle:
                uid = str(src.handle).strip().lstrip("@")
            if not uid:
                source_error(src.id, f"{src.id} 缺少 options.user_id / handle")
                continue
            since = int(since_map.get(src.id, fallback_since) or 0)
            flt = src.filter or {}
            exclude_replies = flt.get("exclude_replies", True)
            params: dict = {
                "userId": uid,
                "includeReplies": "true" if not exclude_replies else "false",
            }
            if since:
                params["sinceTime"] = str(since)

            if last_call and pace > 0:
                wait = pace - (time.monotonic() - last_call)
                if wait > 0:
                    time.sleep(wait)
            resp = self._get(ctx, base + ENDPOINT, params)
            last_call = time.monotonic()
            requests_used += 1
            if resp is None:
                source_error(src.id, f"XFeedAPI @{src.handle or uid} 请求失败（网络错误）")
                continue
            self._record_headers(ctx, resp)
            if resp.status_code == 401:
                errors.append("XFeedAPI API Key 无效（401）")
                break
            if resp.status_code == 402:
                errors.append("XFeedAPI 积分/余额不足（402）")
                break
            if resp.status_code == 404:
                source_error(src.id, f"XFeedAPI @{src.handle or uid} 账号不存在或不可访问（404）")
                continue
            if resp.status_code == 429:
                errors.append("XFeedAPI 触发速率限制（429，未扣费）")
                continue
            if resp.status_code != 200:
                msg = ""
                try:
                    data = resp.json() or {}
                    msg = str(data.get("msg") or data.get("error") or data.get("message") or "")
                except Exception:
                    msg = resp.text[:120]
                source_error(src.id, f"XFeedAPI @{src.handle or uid} HTTP {resp.status_code}: {msg[:120]}")
                continue

            try:
                payload = resp.json() or {}
            except ValueError:
                source_error(src.id, f"XFeedAPI @{src.handle or uid} 返回非 JSON")
                continue
            status = str(payload.get("status") or "success").lower()
            if status not in ("success", "ok", ""):
                source_error(
                    src.id,
                    f"XFeedAPI @{src.handle or uid} 返回错误: {str(payload.get('msg') or status)[:120]}",
                )
                continue
            tweets = payload.get("tweets") or []
            for t in tweets:
                if len(items) >= max_tweets:
                    break
                if not isinstance(t, dict):
                    continue
                tweet_id = str(t.get("id") or "")
                if not tweet_id or tweet_id in seen_ids:
                    continue
                created = parse_datetime(t.get("createdAt"))
                if since and created and created.timestamp() < since - 60:
                    continue
                raw = self._to_raw_item(t, src)
                if raw is None:
                    continue
                seen_ids.add(tweet_id)
                items.append(raw)

        return items, errors
