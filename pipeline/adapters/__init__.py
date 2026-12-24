from pipeline.adapters.base import BaseAdapter, RunContext
from pipeline.adapters.github_releases import GithubReleasesAdapter
from pipeline.adapters.github_trending import GithubTrendingAdapter
from pipeline.adapters.hn import HnAdapter
from pipeline.adapters.html import HtmlAdapter
from pipeline.adapters.huggingface import HuggingfaceAdapter
from pipeline.adapters.json_api import JsonApiAdapter
from pipeline.adapters.rss import RssAdapter
from pipeline.adapters.stepfun import StepfunAdapter
from pipeline.adapters.x_account import XAccountAdapter

ADAPTERS: dict[str, BaseAdapter] = {
    RssAdapter.type_name: RssAdapter(),
    HtmlAdapter.type_name: HtmlAdapter(),
    HnAdapter.type_name: HnAdapter(),
    GithubTrendingAdapter.type_name: GithubTrendingAdapter(),
    GithubReleasesAdapter.type_name: GithubReleasesAdapter(),
    HuggingfaceAdapter.type_name: HuggingfaceAdapter(),
    XAccountAdapter.type_name: XAccountAdapter(),
    JsonApiAdapter.type_name: JsonApiAdapter(),
    StepfunAdapter.type_name: StepfunAdapter(),
}

__all__ = ["ADAPTERS", "BaseAdapter", "RunContext"]
