"""SocialData.tools X/Twitter 只读 Provider。

计费：$0.0002 / 条推文（详见 SocialData Pricing）。为了在最低预算下运行：
- 用 Search 端点把全部启用账号合并成一条查询 `(from:A OR from:B ...) since_time:...`，
  只取上次抓取之后的新推文，避免每个账号固定返回 20 条旧推文造成浪费；
- 每轮最多翻页 max_requests_per_run 次、最多接收 max_tweets_per_run 条；
- 实测中 SocialData 的 Latest 搜索偶发 500（不扣费），此时自动尝试一次 Top 并只保留
  created_at >= since_time 的新推文。
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

from pipeline.adapters.base import parse_datetime, request_with_retry
from pipeline.models import RawItem, utcnow
from pipeline.x_providers import XProvider

if TYPE_CHECKING:
    from pipeline.adapters.base import RunContext
    from pipeline.config import SourceConfig

DEFAULT_BASE = "https://api.socialdata.tools"
TWEET_URL_RE = re.compile(r"https?://t\.co/\w+")


def _parse_tweet_time(tweet: dict) -> datetime | None:
    raw = tweet.get("tweet_created_at") or tweet.get("created_at")
    dt = parse_datetime(raw)
    if dt:
        return dt
    if isinstance(raw, str):
        for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                return datetime.strptime(raw, fmt).astimezone(timezone.utc)
            except ValueError:
                continue
        try:
            return parsedate_to_datetime(raw).astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None
    return None


def _tweet_text(tweet: dict) -> str:
    full = tweet.get("full_text") or tweet.get("text") or ""
    text = str(full)
    # 展开 t.co 链接：把短链替换为 expanded_url（如果有）
    urls = ((tweet.get("entities") or {}).get("urls")) or []
    for u in urls:
        short = u.get("url")
        expanded = u.get("expanded_url") or u.get("unwound_url")
        if short and expanded:
            text = text.replace(short, expanded)
    return text.strip()


class SocialDataProvider(XProvider):
    supports_batch = True

    def fetch_account(self, source, since_id, ctx):  # 单账号路径（通常由批量路径代替）
        return [], since_id

    def fetch_many(self, sources: list["SourceConfig"], since_time: int, ctx: "RunContext") -> tuple[list[RawItem], list[str]]:
        key = os.environ.get("SOCIALDATA_API_KEY", "").strip()
        if not key:
            return [], ["缺少环境变量 SOCIALDATA_API_KEY"]
        base = (os.environ.get("SOCIALDATA_BASE") or DEFAULT_BASE).rstrip("/")
        x_cfg = ctx.x_provider_config
        handles = [s.handle for s in sources if s.handle]
        if not handles:
            return [], []

        query = "(" + " OR ".join(f"from:{h}" for h in handles) + ") -filter:replies -filter:retweets"
        if since_time:
            query += f" since_time:{int(since_time)}"

        handle_to_source = {(s.handle or "").lower(): s for s in sources}
        max_requests = max(1, int(x_cfg.max_requests_per_run or 3))
        max_tweets = max(1, int(x_cfg.max_tweets_per_run or 80))
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

        items: list[RawItem] = []
        errors: list[str] = []
        requests_used = 0
        cursor: str | None = None
        last_search_type = os.environ.get("SOCIALDATA_SEARCH_TYPE", "Latest").strip() or "Latest"

        while requests_used < max_requests and len(items) < max_tweets:
            params: dict = {"query": query, "type": last_search_type}
            if cursor:
                params["cursor"] = cursor
            try:
                resp = request_with_retry(
                    ctx, f"{base}/twitter/search", params=params, headers=headers, timeout=45.0, retries=1
                )
            except Exception as exc:
                errors.append(f"SocialData 请求异常: {type(exc).__name__}: {exc}")
                break
            requests_used += 1

            if resp.status_code == 402:
                errors.append("SocialData 余额不足（402 Payment Required）")
                break
            if resp.status_code != 200:
                msg = ""
                try:
                    msg = (resp.json() or {}).get("message", "")
                except Exception:
                    msg = resp.text[:160]
                # Latest 偶发 500 时，尝试一次 Top（仍然按 since_time 客户端过滤）
                if last_search_type == "Latest":
                    last_search_type = "Top"
                    errors.append(f"SocialData {last_search_type} 回退（上次 {resp.status_code}: {msg[:80]}）")
                    continue
                errors.append(f"SocialData HTTP {resp.status_code}: {msg[:120]}")
                break

            try:
                data = resp.json()
            except ValueError:
                errors.append("SocialData 返回非 JSON")
                break
            tweets = data.get("tweets") or []
            if not tweets:
                break

            oldest_ts: float | None = None
            for t in tweets:
                tweet_id = str(t.get("id_str") or t.get("id") or "")
                text = _tweet_text(t)
                if not tweet_id or not text:
                    continue
                user = t.get("user") or {}
                screen_name = str(user.get("screen_name") or "").strip()
                src = handle_to_source.get(screen_name.lower())
                if src is None:
                    continue
                flt = src.filter or {}
                if flt.get("exclude_replies") and t.get("in_reply_to_status_id_str"):
                    continue
                if flt.get("exclude_retweets") and (text.startswith("RT @") or t.get("retweeted_status")):
                    continue
                created = _parse_tweet_time(t)
                if created:
                    if oldest_ts is None or created.timestamp() < oldest_ts:
                        oldest_ts = created.timestamp()
                    # since_time 过滤（Top 模式可能忽略 since_time）
                    if since_time and created.timestamp() < since_time - 60:
                        continue
                expanded_urls = [
                    u.get("expanded_url")
                    for u in (((t.get("entities") or {}).get("urls")) or [])
                    if u.get("expanded_url")
                ]
                items.append(
                    RawItem(
                        source_id=src.id,
                        source_type=src.type,
                        external_id=tweet_id,
                        url=f"https://x.com/{screen_name}/status/{tweet_id}",
                        title=text.splitlines()[0][:140],
                        author=f"@{screen_name}",
                        published_at=created,
                        fetched_at=utcnow(),
                        content_text=text,
                        metrics={
                            "likes": int(t.get("favorite_count") or 0),
                            "retweets": int(t.get("retweet_count") or 0),
                            "replies": int(t.get("reply_count") or 0),
                        },
                        extra={"expanded_urls": expanded_urls},
                    )
                )
                if len(items) >= max_tweets:
                    break

            next_cursor = data.get("next_cursor")
            if not next_cursor or len(tweets) < 10:
                break
            # 已经翻到早于窗口的推文就不再继续翻页
            if since_time and oldest_ts is not None and oldest_ts < since_time - 60:
                break
            cursor = next_cursor

        return items, errors
