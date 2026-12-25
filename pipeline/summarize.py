from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from pipeline.clean import strip_embedded_html
from pipeline.config import PipelineConfig, TagsFile
from pipeline.llm_client import LLMClient, LLMError
from pipeline.models import Event, SummaryResult

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
NUM_RE = re.compile(r"\d+(?:\.\d+)?")
FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９．", "0123456789.")


def _load_prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text(encoding="utf-8")


def build_system_prompt(tags: TagsFile, prompt_version: str = "v2") -> str:
    template = _load_prompt(f"summarize_system_{prompt_version}.txt")
    enum_lines = []
    for t in tags.enabled_tags():
        line = f'"{t.key}"'
        if t.desc:
            line += f"（{t.desc}）"
        enum_lines.append(line)
    return template.replace("{tags_enum}", "、".join(enum_lines))


def build_user_prompt(event: Event, prompt_version: str = "v2") -> str:
    template = _load_prompt(f"summarize_user_{prompt_version}.txt")
    p = event.primary
    metrics = ", ".join(f"{k}={v}" for k, v in (p.metrics or {}).items() if v not in (None, 0, "", [])) or "无"
    # v2 需要更长的素材来做话题正文：最多送 4000 字符；v3 起包含 HN 讨论等素材，最多送 5000 字符
    if prompt_version >= "v3":
        content_limit = 5000
    elif prompt_version >= "v2":
        content_limit = 4000
    else:
        content_limit = 2000
    return (
        template.replace("{source_name}", event.source_name or p.source_id)
        .replace("{tier}", str(event.tier))
        .replace("{published_at}", p.published_at.isoformat() if p.published_at else "未知")
        .replace("{title}", p.title)
        .replace("{content}", (p.content_text or p.title)[:content_limit])
        .replace("{metrics}", metrics)
    )


def _clean_highlights(raw, texts: str) -> list[str]:
    """高亮词去重并过滤：必须在标题/摘要/正文中原文出现（不区分大小写）。"""
    if not isinstance(raw, list):
        return []
    haystack = texts.lower()
    out: list[str] = []
    for item in raw:
        term = str(item or "").strip()
        if len(term) < 2 or len(term) > 40:
            continue
        if term.lower() not in haystack:
            continue
        if term not in out:
            out.append(term)
        if len(out) >= 8:
            break
    return out


def validate_summary(data: dict, enabled_tags: list[str]) -> tuple[SummaryResult | None, list[str]]:
    """校验 LLM 输出的 JSON（详案 4.7）。返回 (结果, 错误列表)；有错误时结果可能为 None。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return None, ["输出不是 JSON 对象"]

    is_ai = data.get("is_ai_related", True)
    if isinstance(is_ai, str):
        is_ai = is_ai.strip().lower() not in ("false", "no", "0")
    is_ai = bool(is_ai)
    if not is_ai:
        return (
            SummaryResult(
                is_ai_related=False,
                title_zh=str(data.get("title_zh") or ""),
                summary_zh=str(data.get("summary_zh") or ""),
                detail_zh="",
                tag=str(data.get("tag") or ""),
                importance=1,
                entities=[],
                highlights=[],
                confidence=float(data.get("confidence") or 0.0),
                status="ok",
            ),
            [],
        )

    title = str(data.get("title_zh") or "").strip()
    summary = str(data.get("summary_zh") or "").strip()
    detail = str(data.get("detail_zh") or "").strip()
    tag = str(data.get("tag") or "").strip()
    flags: list[str] = []
    if not title:
        errors.append("title_zh 为空")
    elif len(title) > 48:
        errors.append(f"title_zh 过长({len(title)}字)")
    elif len(title) > 30:
        flags.append("title_long")
    # 卡片摘要：目标 70-100 字符，最多不超过 110（适配信息流卡片 5-6 行）；硬范围 20-140
    if not summary:
        errors.append("summary_zh 为空")
    elif not (20 <= len(summary) <= 140):
        errors.append(f"summary_zh 长度不合格({len(summary)}字)")
    else:
        if len(summary) < 50:
            flags.append("summary_short")
        elif len(summary) > 110:
            flags.append("summary_long")
    # 话题正文：目标 160-220 字符，硬上限 240（超长要求 AI 重写压缩）；硬下限 60
    if not detail:
        errors.append("detail_zh 为空")
    elif not (60 <= len(detail) <= 240):
        errors.append(f"detail_zh 长度不合格({len(detail)}字)")
    else:
        if len(detail) < 140:
            flags.append("detail_short")
        elif len(detail) > 220:
            flags.append("detail_long")
    if tag not in enabled_tags:
        errors.append(f"tag 不在枚举内: {tag!r}")
    try:
        importance = int(float(data.get("importance", 3)))
    except (TypeError, ValueError):
        importance = 3
        errors.append("importance 非数字")
    importance = max(1, min(5, importance))
    entities_raw = data.get("entities") or []
    entities = [str(e).strip() for e in entities_raw if str(e).strip()][:5] if isinstance(entities_raw, list) else []
    highlights = _clean_highlights(data.get("highlights"), " ".join([title, summary, detail]))
    if not highlights:
        highlights = [e for e in entities if len(e) >= 2 and e.lower() in " ".join([title, summary, detail]).lower()][:8]
    try:
        confidence = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    result = SummaryResult(
        is_ai_related=True,
        title_zh=title,
        summary_zh=summary,
        detail_zh=detail,
        tag=tag,
        importance=importance,
        entities=entities,
        highlights=highlights,
        confidence=confidence,
        status="ok",
        flags=flags,
    )
    return (result if not errors else None), errors


def check_numbers(summary: str, source_text: str) -> bool:
    """数字一致性检查：摘要中的数字应能在原文（或年份）中找到。返回是否通过。"""
    norm_source = source_text.translate(FULLWIDTH_DIGITS).replace(",", "").replace("，", "")
    for num in NUM_RE.findall(summary.translate(FULLWIDTH_DIGITS)):
        if num not in norm_source:
            return False
    return True


def _truncate_detail(text: str, limit: int = 200) -> str:
    """兜底正文也控制在详情页上限附近：优先在句末截断，否则硬截断加省略号。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    boundary = max(cut.rfind(ch) for ch in "。！？!?；;.")
    if boundary >= limit // 2:
        return cut[: boundary + 1]
    return cut[: limit - 1].rstrip() + "…"


def fallback_summary(event: Event, tags: TagsFile, reason: str = "fallback") -> SummaryResult:
    p = event.primary
    raw_title = (p.title or "").strip()
    title = raw_title if len(raw_title) <= 28 else raw_title[:27] + "…"
    text = re.sub(r"\s+", " ", strip_embedded_html(p.content_text or raw_title)).strip()
    summary = text[:100] + ("…" if len(text) > 100 else "")
    detail = _truncate_detail(text, limit=200)
    return SummaryResult(
        is_ai_related=True,
        title_zh=title,
        summary_zh=summary,
        detail_zh=detail,
        tag=tags.fallback_key(),
        importance=3,
        entities=[],
        highlights=[],
        confidence=0.0,
        status="fallback",
        flags=[reason],
    )


def summarize_event(
    client: LLMClient,
    event: Event,
    tags: TagsFile,
    cfg: PipelineConfig,
) -> SummaryResult:
    enabled_tags = tags.enabled_keys()
    prompt_version = cfg.llm.prompt_version
    system = build_system_prompt(tags, prompt_version)
    user = build_user_prompt(event, prompt_version)
    last_errors: list[str] = []

    models_to_try: list[str] = [client.settings.model]
    if client.settings.fallback_model and client.settings.fallback_model != client.settings.model:
        models_to_try.append(client.settings.fallback_model)

    for model in models_to_try:
        # 同模型重试 1 次（temperature 0），第二次把校验错误作为修正要求反馈给模型
        feedback = ""
        for attempt in range(2):
            try:
                data = client.chat_json(
                    system,
                    user + feedback,
                    model=model,
                    temperature=0.0 if attempt else None,
                    max_tokens=cfg_llm_max_tokens(cfg, client),
                )
            except LLMError as exc:
                last_errors = [f"llm_error:{exc}"]
                feedback = "\n\n【重要】请严格只输出一个合法 JSON 对象，不要输出任何解释或代码块。"
                continue
            result, errors = validate_summary(data, enabled_tags)
            if result is not None:
                result.flags = list(result.flags)
                metric_values = " ".join(str(v) for v in (event.primary.metrics or {}).values() if v not in (None, "", []))
                src_text = " ".join(
                    [
                        event.primary.title,
                        event.primary.content_text,
                        str(event.primary.published_at.year) if event.primary.published_at else "",
                        metric_values,
                    ]
                )
                if result.is_ai_related and not check_numbers(result.summary_zh, src_text):
                    result.flags.append("number_mismatch")
                return result
            last_errors = errors
            feedback = (
                "\n\n【修正要求】上一次输出不合格："
                + "；".join(errors)
                + "。请重新输出严格 JSON 对象并补齐所有字段：title_zh 不超过 28 个字符，summary_zh 为 70-100 个字符的卡片摘要（最多不超过 110 个字符），"
                "detail_zh 为 160-220 个字符的话题正文（最多不超过 240 个字符，中英文、数字、标点都计入），tag 必须从枚举中选择，highlights 必须取自输出原文。"
            )

    fb = fallback_summary(event, tags, reason="fallback")
    if last_errors:
        fb.flags.append(last_errors[0][:80])
    return fb


def cfg_llm_max_tokens(cfg: PipelineConfig, client: LLMClient) -> int:
    return int(client.settings.max_output_tokens or 400)


def summarize_events(
    client: LLMClient,
    events: list[Event],
    tags: TagsFile,
    cfg: PipelineConfig,
) -> None:
    """并发摘要，结果直接写入 event.summary。"""
    if not events:
        return
    workers = max(1, int(cfg.llm.concurrency))
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(summarize_event, client, ev, tags, cfg): idx for idx, ev in enumerate(events)}
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                result = fut.result()
            except Exception as exc:  # 极端情况兜底，不丢条目
                result = fallback_summary(events[idx], tags, reason=f"exception:{type(exc).__name__}")
            with lock:
                events[idx].summary = result
