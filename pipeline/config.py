from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = PROJECT_ROOT / "config" / "sources.yaml"
TAGS_PATH = PROJECT_ROOT / "config" / "tags.yaml"
PIPELINE_PATH = PROJECT_ROOT / "config" / "pipeline.yaml"

SOURCE_ID_RE = re.compile(r"^[a-z0-9_]+$")
DEFAULT_KEYS = ("enabled", "fetch_interval_min", "timeout_sec", "max_items_per_run")


class ConfigError(Exception):
    pass


# --------------------------------------------------------------------------- env


def load_dotenv(path: Path | str | None = None) -> None:
    """把项目根目录 .env 读入 os.environ（不覆盖已存在的环境变量）。"""
    env_path = Path(path) if path else PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# --------------------------------------------------------------------------- sources


class HtmlParserConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str | None = None
    list_selector: str | None = None
    link_regex: str | None = None
    title_selector: str | None = None
    date_selector: str | None = None
    content_selector: str | None = None
    max_detail_fetches: int = 10
    # 单页多条目模式（如更新日志/列表页自带标题、日期、链接）：设置 item_selector 即可直接从列表节点抽取，不再抓详情页
    item_selector: str | None = None
    item_title_selector: str | None = None
    item_content_selector: str | None = None
    item_link_selector: str | None = None
    # 标题分节模式：item_selector 匹配章节标题（如 h2），正文取到下一个同级标题之前
    item_section_mode: bool = False
    # 少数站点把静态正文放在 <noscript> 中（无 JS 兜底页），开启则保留 noscript 节点参与解析
    keep_noscript: bool = False


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    type: str
    url: str | None = None
    handle: str | None = None
    vendor: str | None = None
    tier: int = 2
    enabled: bool = True
    fetch_interval_min: int = 60
    max_items_per_run: int = 20
    timeout_sec: int = 20
    tag_hint: str | None = None
    parser: HtmlParserConfig | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    filter: dict[str, Any] = Field(default_factory=dict)


class XProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = "none"
    monthly_budget_usd: float = 10
    max_requests_per_run: int = 3
    max_tweets_per_run: int = 80
    first_run_lookback_hours: int = 24
    count_per_user: int = 20
    min_request_interval_sec: float = 0.4


class LLMFileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "deepseek-flash"
    fallback_model: str = ""
    temperature: float = 0.2
    max_output_tokens: int = 1500
    # 额外请求体参数（例如 DeepSeek 的 {"thinking": {"type": "disabled"}} 关闭思考以提速降本）
    extra_body: dict[str, Any] = Field(default_factory=dict)


class SourcesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    x_provider: XProviderConfig = Field(default_factory=XProviderConfig)
    llm: LLMFileConfig = Field(default_factory=LLMFileConfig)
    tags_config: str = "config/tags.yaml"
    defaults: dict[str, Any] = Field(default_factory=dict)
    sources: list[SourceConfig] = Field(default_factory=list)

    def by_id(self, source_id: str) -> SourceConfig | None:
        for s in self.sources:
            if s.id == source_id:
                return s
        return None


def validate_source_dict(raw: dict[str, Any], known_types: set[str] | None = None) -> list[str]:
    """校验单个信源定义，返回错误列表（空列表 = 合法）。"""
    errors: list[str] = []
    if not isinstance(raw, dict):
        return ["source 必须是 mapping"]
    sid = raw.get("id", "<missing>")

    def err(msg: str) -> None:
        errors.append(f"[{sid}] {msg}")

    if not isinstance(raw.get("id"), str) or not SOURCE_ID_RE.match(raw.get("id", "")):
        err("id 必填，且只能包含小写字母/数字/下划线")
    if not isinstance(raw.get("name"), str) or not raw.get("name", "").strip():
        err("name 必填")
    stype = raw.get("type")
    if not isinstance(stype, str) or not stype:
        err("type 必填")
    elif known_types is not None and stype not in known_types:
        err(f"未知 type={stype!r}，可选: {sorted(known_types)}")
    tier = raw.get("tier", 2)
    if not isinstance(tier, int) or isinstance(tier, bool) or tier not in (0, 1, 2, 3):
        err("tier 必须是 0/1/2/3 整数")
    for key, lo, hi in (
        ("fetch_interval_min", 5, 60 * 24 * 7),
        ("max_items_per_run", 1, 100),
        ("timeout_sec", 3, 120),
    ):
        if key in raw:
            val = raw[key]
            if not isinstance(val, int) or isinstance(val, bool) or not (lo <= val <= hi):
                err(f"{key} 必须是 {lo}-{hi} 的整数")
    if stype in ("rss", "html", "json_api") and not raw.get("url"):
        err(f"type={stype} 必须提供 url")
    if stype == "json_api" and not (raw.get("options") or {}).get("items_path"):
        err("type=json_api 必须提供 options.items_path")
    if stype == "x_account" and not raw.get("handle"):
        err("type=x_account 必须提供 handle")
    if stype == "huggingface" and not (raw.get("options") or {}).get("endpoint"):
        err("type=huggingface 必须提供 options.endpoint")
    if raw.get("url") and not str(raw["url"]).startswith(("http://", "https://")):
        err("url 必须以 http:// 或 https:// 开头")

    try:
        SourceConfig.model_validate(raw)
    except ValidationError as exc:
        for e in exc.errors():
            loc = ".".join(str(x) for x in e.get("loc", []))
            err(f"{loc or '字段'}: {e.get('msg')}")
    return errors


def load_sources_file(path: Path | str | None = None) -> SourcesFile:
    """读取并校验 sources.yaml；任何问题抛 ConfigError（包含全部错误）。"""
    from pipeline.adapters import ADAPTERS  # 延迟导入避免循环依赖

    cfg_path = Path(path) if path else SOURCES_PATH
    if not cfg_path.exists():
        raise ConfigError(f"找不到信源配置: {cfg_path}")
    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("sources.yaml 顶层必须是 mapping")

    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError("defaults 必须是 mapping")

    raw_sources = data.get("sources") or []
    if not isinstance(raw_sources, list):
        raise ConfigError("sources 必须是列表")

    known_types = set(ADAPTERS.keys())
    errors: list[str] = []
    seen_ids: set[str] = set()
    prepared: list[dict[str, Any]] = []
    for i, raw in enumerate(raw_sources):
        if not isinstance(raw, dict):
            errors.append(f"sources[{i}] 必须是 mapping")
            continue
        merged = dict(raw)
        for k in DEFAULT_KEYS:
            if k not in merged and k in defaults:
                merged[k] = defaults[k]
        merged.setdefault("enabled", True)
        sid = merged.get("id")
        if isinstance(sid, str):
            if sid in seen_ids:
                errors.append(f"[{sid}] id 重复")
            seen_ids.add(sid)
        errors.extend(validate_source_dict(merged, known_types))
        prepared.append(merged)
    if errors:
        raise ConfigError("信源配置校验失败:\n  " + "\n  ".join(errors))

    top = {k: v for k, v in data.items() if k not in ("sources", "defaults")}
    top["defaults"] = defaults
    try:
        return SourcesFile.model_validate({**top, "sources": prepared})
    except ValidationError as exc:
        raise ConfigError(f"配置校验失败: {exc}") from exc


# --------------------------------------------------------------------------- tags


class TagDef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    desc: str = ""
    enabled: bool = True
    fallback: bool = False


class TagsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    tags: list[TagDef] = Field(default_factory=list)
    aliases: dict[str, str] = Field(default_factory=dict)

    def enabled_tags(self) -> list[TagDef]:
        return [t for t in self.tags if t.enabled]

    def enabled_keys(self) -> list[str]:
        return [t.key for t in self.tags if t.enabled]

    def fallback_key(self) -> str:
        for t in self.tags:
            if t.enabled and t.fallback:
                return t.key
        return self.enabled_keys()[-1] if self.enabled_keys() else "其他"

    def tags_version(self) -> str:
        return "|".join(self.enabled_keys())


def validate_tags_dict(raw: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    try:
        parsed = TagsFile.model_validate(raw)
    except ValidationError as exc:
        return [f"tags.yaml 字段错误: {exc}"]
    keys: list[str] = []
    for t in parsed.tags:
        if not t.key or not t.key.strip():
            errors.append("标签 key 不能为空")
        elif len(t.key) > 8:
            errors.append(f"[{t.key}] 标签长度不能超过 8 个字")
        if t.key in keys:
            errors.append(f"[{t.key}] 标签重复")
        keys.append(t.key)
    fallbacks = [t for t in parsed.tags if t.enabled and t.fallback]
    if len(fallbacks) != 1:
        errors.append(f"必须恰好有 1 个 enabled 的 fallback 标签，当前 {len(fallbacks)} 个")
    if not any(t.enabled for t in parsed.tags):
        errors.append("至少需要 1 个 enabled 标签")
    for old, new in parsed.aliases.items():
        if new not in keys:
            errors.append(f"aliases 目标不存在: {old} -> {new}")
    return errors


def load_tags_file(path: Path | str | None = None) -> TagsFile:
    cfg_path = Path(path) if path else TAGS_PATH
    if not cfg_path.exists():
        raise ConfigError(f"找不到标签配置: {cfg_path}")
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    errors = validate_tags_dict(data)
    if errors:
        raise ConfigError("标签配置校验失败:\n  " + "\n  ".join(errors))
    return TagsFile.model_validate(data)


# --------------------------------------------------------------------------- pipeline config


class ScoringConfig(BaseModel):
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "tier": 0.40,
            "engagement": 0.20,
            "keyword": 0.20,
            "vendor": 0.10,
            "freshness": 0.10,
        }
    )
    threshold: float = 45
    global_max_per_run: int = 60
    freshness_full_hours: float = 2
    freshness_zero_hours: float = 48


class LlmDedupConfig(BaseModel):
    enabled: bool = True
    max_pairs: int = 20
    confidence_threshold: float = 0.7
    time_window_hours: float = 48


class LlmRunConfig(BaseModel):
    concurrency: int = 5
    timeout_sec: int = 90
    json_mode: bool = True
    prompt_version: str = "v1"
    llm_dedup: LlmDedupConfig = Field(default_factory=LlmDedupConfig)


class HttpConfig(BaseModel):
    user_agent: str = "Mozilla/5.0 (compatible; AIDailyBot/1.0)"
    timeout_sec: int = 20
    max_workers: int = 6
    # 反爬策略：随机浏览器请求头 / curl_cffi TLS 指纹回退 / Playwright 无头浏览器回退
    random_headers: bool = True
    curl_fallback: bool = True
    browser_fallback: bool = True
    browser_timeout_sec: int = 30


class AiFilterConfig(BaseModel):
    skip_filter_tier_max: int = 1
    max_age_days: int = 7
    keywords: list[str] = Field(default_factory=list)


class EnrichmentConfig(BaseModel):
    """S2.5 正文补全：对正文过短的条目抓取原文/README，为长摘要与话题正文提供素材。"""

    enabled: bool = True
    min_content_chars: int = 500
    max_chars: int = 5000
    timeout_sec: int = 8
    max_workers: int = 8
    max_fetches_per_run: int = 40
    github_readme: bool = True
    hf_readme: bool = True


class PipelineConfig(BaseModel):
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    engagement: dict[str, float] = Field(
        default_factory=lambda: {"hn_points": 500, "hf_likes": 500, "gh_stars_today": 500}
    )
    watched_vendors: list[str] = Field(default_factory=list)
    ai_filter: AiFilterConfig = Field(default_factory=AiFilterConfig)
    high_signal_keywords: list[str] = Field(default_factory=list)
    llm: LlmRunConfig = Field(default_factory=LlmRunConfig)
    http: HttpConfig = Field(default_factory=HttpConfig)
    enrichment: EnrichmentConfig = Field(default_factory=EnrichmentConfig)


def load_pipeline_config(path: Path | str | None = None) -> PipelineConfig:
    cfg_path = Path(path) if path else PIPELINE_PATH
    if not cfg_path.exists():
        return PipelineConfig()
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    try:
        cfg = PipelineConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"pipeline.yaml 校验失败: {exc}") from exc
    # prompt 版本在 sources.yaml 的 llm.prompt_version 或 pipeline.yaml 里配置，默认 v2
    return cfg


# --------------------------------------------------------------------------- LLM settings


class ResolvedLLM(BaseModel):
    base_url: str
    api_key: str
    model: str
    fallback_model: str = ""
    temperature: float = 0.2
    max_output_tokens: int = 1500
    extra_body: dict[str, Any] = Field(default_factory=dict)


def resolve_llm(sources_file: SourcesFile) -> ResolvedLLM:
    """环境变量优先，其次 sources.yaml 的 llm 段。"""
    cfg = sources_file.llm
    base_url = env("LLM_BASE_URL") or env("BASE_URL_OPENAI") or "https://api.deepseek.com"
    api_key = env("LLM_API_KEY") or env("DEEPSEEK_API_KEY")
    model = env("LLM_MODEL") or env("MODEL") or cfg.model
    return ResolvedLLM(
        base_url=base_url.rstrip("/"),
        api_key=api_key,
        model=model,
        fallback_model=cfg.fallback_model,
        temperature=cfg.temperature,
        max_output_tokens=cfg.max_output_tokens,
        extra_body=cfg.extra_body,
    )
