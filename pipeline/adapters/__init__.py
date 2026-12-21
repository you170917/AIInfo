from pipeline.adapters.base import BaseAdapter, RunContext
from pipeline.adapters.github_trending import GithubTrendingAdapter
from pipeline.adapters.hn import HnAdapter
from pipeline.adapters.html import HtmlAdapter
from pipeline.adapters.huggingface import HuggingfaceAdapter
from pipeline.adapters.rss import RssAdapter
from pipeline.adapters.x_account import XAccountAdapter

ADAPTERS: dict[str, BaseAdapter] = {
    RssAdapter.type_name: RssAdapter(),
    HtmlAdapter.type_name: HtmlAdapter(),
    HnAdapter.type_name: HnAdapter(),
    GithubTrendingAdapter.type_name: GithubTrendingAdapter(),
    HuggingfaceAdapter.type_name: HuggingfaceAdapter(),
    XAccountAdapter.type_name: XAccountAdapter(),
}

__all__ = ["ADAPTERS", "BaseAdapter", "RunContext"]
