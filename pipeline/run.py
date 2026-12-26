from __future__ import annotations

import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from pipeline.adapters import ADAPTERS, RunContext
from pipeline.adapters.base import parse_datetime
from pipeline.clean import BEIJING_TZ, clean_item, sha1
from pipeline.config import (
    PROJECT_ROOT,
    ConfigError,
    PipelineConfig,
    SourceConfig,
    TagsFile,
    XProviderConfig,
    load_dotenv,
    load_pipeline_config,
    load_sources_file,
    load_tags_file,
    resolve_llm,
)
from pipeline.d1_client import StoreError, WorkerStore, store_from_env
from pipeline.dedup import apply_merges, candidate_pairs, cluster_to_event, local_cluster
from pipeline.dedup.crossrun import filter_existing_clusters
from pipeline.dedup.llm_judge import judge_same_event
from pipeline.enrich import enrich_clusters
from pipeline.llm_client import LLMClient
from pipeline.models import Event, RawItem, SourceState, utcnow
from pipeline.score import hard_filter, score_event
from pipeline.summarize import summarize_events
from pipeline.x_providers import get_provider


@dataclass
class RuntimeSource:
    config: SourceConfig
    state: SourceState
    health: str = "ok"
    consecutive_failures: int = 0
    last_success_at: str | None = None
    last_error: str | None = None
    last_item_at: str | None = None
    origin: str = "yaml"
    base_enabled: bool = True
    override_status: str | None = None


@dataclass
class SourceReport:
    source_id: str
    name: str
    fetched: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class RunOutcome:
    events: list[Event] = field(default_factory=list)
    source_reports: list[SourceReport] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    llm_usage: dict[str, int] = field(default_factory=dict)
    elapsed_sec: float = 0.0


def _fetch_one(source: SourceConfig, state: SourceState, ctx: RunContext) -> tuple[list[RawItem], SourceState, list[str]]:
    adapter = ADAPTERS.get(source.type)
    if adapter is None:
        return [], state, [f"未知适配器类型 {source.type}"]
    try:
        result = adapter.fetch(source, state, ctx)
        return result.items, result.state, result.errors
    except Exception as exc:
        return [], state, [f"适配器异常: {type(exc).__name__}: {exc}"]


def _is_due(rt: RuntimeSource, now: datetime, ignore_interval: bool) -> bool:
    if ignore_interval:
        return True
    last = rt.state.extra.get("last_fetched_at")
    if not last:
        return True
    last_dt = parse_datetime(last)
    if last_dt is None:
        return True
    elapsed = (now - last_dt).total_seconds()
    return elapsed >= max(0, rt.config.fetch_interval_min * 60 - 120)


def _fetch_x_batch(
    group: list[RuntimeSource],
    ctx: RunContext,
    now: datetime,
    x_cfg: XProviderConfig,
) -> dict[str, tuple[list[RawItem], SourceState, list[str]]]:
    """SocialData 等批量 X Provider：一次搜索请求覆盖所有启用的 X 账号。"""
    out: dict[str, tuple[list[RawItem], SourceState, list[str]]] = {
        rt.config.id: ([], rt.state, []) for rt in group
    }
    provider = get_provider(x_cfg)
    if not hasattr(provider, "fetch_many"):
        errors = ["当前 X Provider 不支持批量抓取"]
        for rt in group:
            out[rt.config.id] = ([], rt.state, list(errors))
        return out

    lookback_hours = max(1, int(x_cfg.first_run_lookback_hours or 24))
    last_times = [rt.state.last_published_at for rt in group if rt.state.last_published_at]
    if len(last_times) < len(group):
        since_dt = min(last_times + [now - timedelta(hours=lookback_hours)])
    else:
        since_dt = min(last_times)
    since_time = int(since_dt.timestamp()) - 300  # 5 分钟重叠防漏

    # 按条计费的 Provider（如 XFeedAPI）按每个账号各自的 last_published_at 计算增量窗口，
    # 避免某个长期不发推的账号把整组 since_time 拖得很早而重复计费。
    since_by_source: dict[str, int] = {}
    floor_dt = now - timedelta(days=7)  # 更早推文会被 max_age_days 过滤，不再回溯
    for rt in group:
        last = rt.state.last_published_at
        base_dt = last if last else (now - timedelta(hours=lookback_hours))
        if base_dt < floor_dt:
            base_dt = floor_dt
        since_by_source[rt.config.id] = int(base_dt.timestamp()) - 300

    try:
        if getattr(provider, "per_source_since_time", False):
            items, errors = provider.fetch_many([rt.config for rt in group], since_by_source, ctx)
        else:
            items, errors = provider.fetch_many([rt.config for rt in group], since_time, ctx)
    except Exception as exc:
        items, errors = [], [f"X 批量采集异常: {type(exc).__name__}: {exc}"]

    by_source: dict[str, list[RawItem]] = {}
    for it in items:
        by_source.setdefault(it.source_id, []).append(it)
    per_source_errors = getattr(provider, "errors_by_source", None) or {}

    for rt in group:
        sid = rt.config.id
        state = rt.state.model_copy(deep=True)
        seen_ids = list(state.extra.get("seen_ids") or [])
        seen_set = set(seen_ids)
        candidates = [it for it in by_source.get(sid, []) if it.external_id not in seen_set]
        candidates.sort(
            key=lambda it: it.published_at.timestamp() if it.published_at else 0,
            reverse=True,
        )
        candidates = candidates[: rt.config.max_items_per_run]
        for it in candidates:
            seen_ids.append(it.external_id)
            seen_set.add(it.external_id)
        state.extra["seen_ids"] = seen_ids[-2000:]
        if candidates:
            newest = candidates[0]
            state.last_external_id = newest.external_id
            published = [it.published_at for it in candidates if it.published_at]
            if published:
                newest_dt = max(published)
                if state.last_published_at is None or newest_dt > state.last_published_at:
                    state.last_published_at = newest_dt
        sid_errors = list(errors) + list(per_source_errors.get(sid, []))
        out[sid] = (candidates, state, sid_errors)
    return out


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_beijing(dt: datetime | None) -> str | None:
    """发布时间统一序列化为北京时间（+08:00，固定秒级格式便于 D1 字符串排序）。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _build_item_payloads(events: list[Event], now: datetime, sources_map: dict[str, SourceConfig]) -> list[dict]:
    now_iso = _iso(now)
    payloads: list[dict] = []
    for ev in events:
        p = ev.primary
        s = ev.summary
        if s is None:
            continue
        event_key = sha1(p.canonical_url or p.raw_id or p.url)
        src_cfg = sources_map.get(p.source_id)
        links = [
            {
                "source_id": r.source_id,
                "source_name": r.source_name,
                "source_url": r.source_url,
                "title": r.title or r.source_name,
                "published_at": _iso_beijing(r.published_at),
                "is_primary": False,
            }
            for r in ev.related
        ]
        payloads.append(
            {
                "event_key": event_key,
                "title_zh": s.title_zh,
                "summary_zh": s.summary_zh,
                "detail_zh": s.detail_zh,
                "tag": s.tag,
                "importance": s.importance,
                "entities": s.entities,
                "highlights": s.highlights,
                "vendor": (src_cfg.vendor if src_cfg else None),
                "source_id": p.source_id,
                "source_name": ev.source_name,
                "source_type": p.source_type,
                "source_url": p.url,
                "source_tier": ev.tier,
                "published_at": _iso_beijing(p.published_at) or _iso_beijing(now),
                "first_seen_at": now_iso,
                "updated_at": now_iso,
                "score": ev.score,
                "heat": len(ev.related),
                "simhash": ev.simhash,
                "metrics": p.metrics or {},
                "images": list(p.images or [])[:8],
                "summary_status": s.status,
                "quality_flags": s.flags,
                "raw_title": p.title,
                "raw_excerpt": (p.content_text or "")[:500],
                "is_ad": False,
                "links": links,
            }
        )
    return payloads


def _resolve_runtime_sources(
    sources_file,
    store: WorkerStore | None,
    verbose: bool,
) -> list[RuntimeSource]:
    if store is None:
        return [
            RuntimeSource(config=s, state=SourceState(source_id=s.id), health="ok", base_enabled=s.enabled)
            for s in sources_file.sources
        ]

    yaml_payload = [s.model_dump(exclude_none=True) for s in sources_file.sources]
    sync = store.sync_sources(yaml_payload)
    states = sync.get("states") or {}
    runtimes: list[RuntimeSource] = []
    for row in sync.get("sources") or []:
        sid = row.get("id")
        override = row.get("override_status")
        if override == "deleted" or not sid:
            continue
        cfg_dict = dict(row.get("config") or {})
        base_enabled = bool(row.get("base_enabled"))
        eff_enabled = override == "enabled" or (override is None and base_enabled)
        cfg_dict["id"] = sid
        cfg_dict["enabled"] = eff_enabled
        try:
            cfg = SourceConfig.model_validate(cfg_dict)
        except ValidationError as exc:
            if verbose:
                print(f"     ! 运行态信源配置非法，跳过 {sid}: {exc}", file=sys.stderr)
            continue
        st = states.get(sid) or {}
        state = SourceState(
            source_id=sid,
            etag=st.get("etag"),
            last_modified=st.get("last_modified"),
            last_external_id=st.get("last_external_id"),
            last_published_at=parse_datetime(st.get("last_published_at")),
            extra=dict(st.get("extra") or {}),
        )
        runtimes.append(
            RuntimeSource(
                config=cfg,
                state=state,
                health=row.get("health") or "ok",
                consecutive_failures=int(row.get("consecutive_failures") or 0),
                last_success_at=row.get("last_success_at"),
                last_error=row.get("last_error"),
                last_item_at=row.get("last_item_at"),
                origin=row.get("origin") or "yaml",
                base_enabled=base_enabled,
                override_status=override,
            )
        )
    return runtimes


def run_pipeline(
    *,
    only: list[str] | None = None,
    dry_run: bool = False,
    print_results: bool = True,
    no_llm_dedup: bool = False,
    limit: int | None = None,
    save_json: str | None = None,
    ignore_interval: bool = False,
    verbose: bool = True,
) -> RunOutcome:
    started = time.perf_counter()
    load_dotenv()
    sources_file = load_sources_file()
    cfg_path = PROJECT_ROOT / sources_file.tags_config
    tags: TagsFile = load_tags_file(cfg_path if cfg_path.exists() else None)
    cfg: PipelineConfig = load_pipeline_config()
    llm_settings = resolve_llm(sources_file)
    if not llm_settings.api_key:
        raise RuntimeError("缺少 LLM API Key：请在 .env 配置 DEEPSEEK_API_KEY（或 LLM_API_KEY）")

    store = None if dry_run else store_from_env()
    now = datetime.now(timezone.utc)
    started_iso = _iso(now)
    run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"

    runtimes = _resolve_runtime_sources(sources_file, store, verbose)
    runtime_map = {rt.config.id: rt for rt in runtimes}

    if only:
        missing = [sid for sid in only if sid not in runtime_map]
        if missing:
            raise RuntimeError(f"--only 指定了不存在的 source_id: {', '.join(missing)}")
        active = [runtime_map[sid] for sid in only]
    else:
        active = [
            rt
            for rt in runtimes
            if rt.config.enabled and rt.health != "paused" and _is_due(rt, now, ignore_interval)
        ]
    not_due = [rt.config.id for rt in runtimes if rt.config.enabled and rt.health != "paused" and rt not in active] if not only else []

    if not store and verbose:
        print("[i] 未配置 WORKER_BASE_URL/INTERNAL_TOKEN（或 --dry-run），本次为本地 dry-run，不写数据库", file=sys.stderr)
    elif store and verbose:
        print(f"[S0] 运行态信源 {len(runtimes)} 个，启用且到期 {len(active)} 个（跳过未到期 {len(not_due)} 个）", file=sys.stderr)

    reports: dict[str, SourceReport] = {}
    raw_items: list[RawItem] = []

    if not active:
        stats_noop: dict[str, Any] = {
            "run_id": run_id,
            "mode": "persist" if store else "dry-run",
            "raw_fetched": 0,
            "cleaned": 0,
            "enriched": 0,
            "events_after_dedup": 0,
            "events_final": 0,
            "selected_for_summary": 0,
            "final": 0,
            "dropped": {},
            "llm_dedup_pairs": 0,
            "llm_dedup_merged": 0,
            "fallback_count": 0,
            "flag_counts": {},
            "active_sources": [],
            "not_due_sources": not_due,
            "skipped": "no_due_sources",
        }
        if verbose:
            print("[S1] 无到期信源，本轮跳过（不调用 LLM、不写入运行记录）", file=sys.stderr)
        return RunOutcome(stats=stats_noop, elapsed_sec=time.perf_counter() - started)

    if verbose:
        print(f"[S1] 并发采集 {len(active)} 个信源 ...", file=sys.stderr)

    fetch_stats: dict[str, int] = {}
    with httpx.Client(
        headers={"User-Agent": cfg.http.user_agent},
        follow_redirects=True,
        timeout=cfg.http.timeout_sec,
    ) as client:
        ctx = RunContext(
            client=client,
            config=cfg,
            now=now,
            x_provider_config=sources_file.x_provider or XProviderConfig(),
            fetch_stats=fetch_stats,
        )
        x_cfg = ctx.x_provider_config
        use_x_batch = False
        if x_cfg.type and x_cfg.type.lower() not in ("", "none"):
            try:
                use_x_batch = bool(getattr(get_provider(x_cfg), "supports_batch", False))
            except Exception:
                use_x_batch = False
        x_group = [rt for rt in active if rt.config.type == "x_account" and use_x_batch]
        regular = [rt for rt in active if rt not in x_group]

        results: dict[str, tuple[list[RawItem], SourceState, list[str]]] = {}
        with ThreadPoolExecutor(max_workers=max(1, cfg.http.max_workers)) as pool:
            futures = {pool.submit(_fetch_one, rt.config, rt.state, ctx): rt for rt in regular}
            x_future = pool.submit(_fetch_x_batch, x_group, ctx, now, x_cfg) if x_group else None
            for fut in as_completed(futures):
                rt = futures[fut]
                results[rt.config.id] = fut.result()
            if x_future is not None:
                try:
                    results.update(x_future.result())
                except Exception as exc:
                    for rt in x_group:
                        results[rt.config.id] = ([], rt.state, [f"X 批量异常: {type(exc).__name__}: {exc}"])

        for rt in active:
            sid = rt.config.id
            items, new_state, errs = results.get(sid, ([], rt.state, ["未返回结果"]))
            rt.state = new_state
            reports[sid] = SourceReport(source_id=sid, name=rt.config.name, fetched=len(items), errors=list(errs))
            raw_items.extend(items)
            if verbose:
                err_text = ""
                if errs:
                    err_text = f", {len(errs)} 个错误: {errs[0][:90]}"
                print(f"     - {sid:<22} {len(items)} 条{err_text}", file=sys.stderr)

    if verbose and not_due:
        print(f"     （未到期跳过: {', '.join(not_due)}）", file=sys.stderr)

    # S2 清洗标准化
    cleaned: list[RawItem] = [clean_item(it) for it in raw_items if it.title and it.url]
    if verbose:
        print(f"[S2] 清洗完成: {len(cleaned)} 条有效", file=sys.stderr)

    # S3 去重聚合
    clusters = local_cluster(cleaned, {sid: rt.config for sid, rt in runtime_map.items()})
    if verbose:
        print(f"[S3] 本地去重聚合: {len(clusters)} 个事件（原始 {len(cleaned)} 条）", file=sys.stderr)

    # 跨语言 LLM 同事件判定（先做轮内合并，再与 D1 历史条目比对）
    llm_cfg = llm_settings.model_copy()
    client_llm = LLMClient(
        llm_cfg,
        timeout_sec=cfg.llm.timeout_sec,
        json_mode=cfg.llm.json_mode,
        max_retries=1,
    )
    dedup_cfg = cfg.llm.llm_dedup
    pairs_asked = 0
    merged_count = 0
    if (not no_llm_dedup) and dedup_cfg.enabled and len(clusters) > 1:
        pairs = candidate_pairs(clusters, dedup_cfg.max_pairs, dedup_cfg.time_window_hours)
        source_names = {sid: rt.config.name for sid, rt in runtime_map.items()}
        merge_pairs: list[tuple[int, int]] = []
        if pairs and verbose:
            print(f"[S3] LLM 同事件判定候选 {len(pairs)} 对 ...", file=sys.stderr)
        for i, j in pairs:
            pairs_asked += 1
            same, conf, _reason = judge_same_event(client_llm, clusters[i], clusters[j], source_names)
            if same and conf >= dedup_cfg.confidence_threshold:
                merge_pairs.append((i, j))
        if merge_pairs:
            before = len(clusters)
            clusters = apply_merges(clusters, merge_pairs, {sid: rt.config for sid, rt in runtime_map.items()})
            merged_count = before - len(clusters)
            if verbose:
                print(f"[S3] LLM 判定合并 {len(merge_pairs)} 对，事件数 {len(clusters)}", file=sys.stderr)

    # S3.5 跨轮次去重：与 D1 已入库条目比对（URL + SimHash），避免重复摘要/重复卡片。
    # 回看窗口必须覆盖 max_age_days（默认 7 天）+ 24h 缓冲，否则 3-7 天前的旧条目会绕过跨轮去重被反复摘要和 upsert。
    cross_dropped: dict[str, int] = {}
    if store is not None and clusters:
        max_age_days = getattr(cfg.ai_filter, "max_age_days", 7)
        lookback_hours = max(72, int(max_age_days) * 24 + 24)
        try:
            existing_items = store.recent_items(hours=lookback_hours, limit=600)
        except StoreError as exc:
            existing_items = []
            if verbose:
                print(f"     ! 读取 D1 最近条目失败（跳过跨轮去重）: {exc}", file=sys.stderr)
        if existing_items:
            before_cross = len(clusters)
            clusters, cross_dropped = filter_existing_clusters(clusters, existing_items)
            if verbose and before_cross != len(clusters):
                detail = ", ".join(f"{k}={v}" for k, v in cross_dropped.items() if v)
                print(f"[S3] 跨轮去重: 丢弃 {before_cross - len(clusters)} 个已入库事件（{detail}）", file=sys.stderr)

    # S2.5 正文补全
    enriched_count = 0
    if cfg.enrichment.enabled and clusters:
        if verbose:
            print(
                f"[S2.5] 正文补全：抓取正文不足 {cfg.enrichment.min_content_chars} 字符的原文/README ...",
                file=sys.stderr,
            )
        with httpx.Client(
            headers={"User-Agent": cfg.http.user_agent},
            follow_redirects=True,
            timeout=cfg.enrichment.timeout_sec,
        ) as eclient:
            ectx = RunContext(
                client=eclient,
                config=cfg,
                now=now,
                x_provider_config=sources_file.x_provider or XProviderConfig(),
                fetch_stats=fetch_stats,
            )
            enriched_count = enrich_clusters(clusters, ectx, cfg)
        if verbose:
            print(f"[S2.5] 成功补全 {enriched_count} 条正文", file=sys.stderr)

    # S4 筛选与打分
    events: list[Event] = [cluster_to_event(c, {sid: rt.config for sid, rt in runtime_map.items()}) for c in clusters]
    drop_counts: dict[str, int] = {}
    scored: list[tuple[float, Event]] = []
    threshold = cfg.scoring.threshold
    for ev in events:
        src_cfg = runtime_map[ev.primary.source_id].config if ev.primary.source_id in runtime_map else None
        reason = hard_filter(ev, src_cfg, cfg, now)
        if reason:
            drop_counts[reason] = drop_counts.get(reason, 0) + 1
            ev.drop_reason = reason
            continue
        score, _comp = score_event(ev, src_cfg, cfg, now)
        ev.score = score
        if score < threshold:
            drop_counts["below_threshold"] = drop_counts.get("below_threshold", 0) + 1
            ev.drop_reason = "below_threshold"
            continue
        scored.append((score, ev))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    cap = cfg.scoring.global_max_per_run
    if limit is not None:
        cap = min(cap, limit)
    selected = [ev for _, ev in scored[:cap]]

    # S5 AI 摘要
    if verbose:
        print(f"[S5] DeepSeek 摘要 {len(selected)} 条（模型 {llm_settings.model}）...", file=sys.stderr)
    summarize_events(client_llm, selected, tags, cfg)

    final_events = [ev for ev in selected if ev.summary is not None and ev.summary.is_ai_related]
    not_ai = len(selected) - len(final_events)
    if not_ai:
        drop_counts["llm_not_ai"] = drop_counts.get("llm_not_ai", 0) + not_ai
    final_events.sort(key=lambda ev: ev.score, reverse=True)

    elapsed = time.perf_counter() - started
    finished_iso = _iso(utcnow())
    stats: dict[str, Any] = {
        "run_id": run_id,
        "mode": "persist" if store else "dry-run",
        "raw_fetched": len(raw_items),
        "cleaned": len(cleaned),
        "enriched": enriched_count,
        "events_after_dedup": len(clusters) + merged_count,
        "events_final": len(clusters),
        "selected_for_summary": len(selected),
        "final": len(final_events),
        "dropped": drop_counts,
        "llm_dedup_pairs": pairs_asked,
        "llm_dedup_merged": merged_count,
        "cross_run_dropped": cross_dropped,
        "fetch_fallbacks": dict(fetch_stats),
        "fallback_count": sum(1 for ev in final_events if ev.summary and ev.summary.status == "fallback"),
        "flag_counts": _flag_counts(final_events),
        "active_sources": [rt.config.id for rt in active],
        "not_due_sources": not_due,
    }

    # S6 入库 + S8 运行记录 / 信源健康（仅配置了 Worker 且非 dry-run）
    if store is not None:
        try:
            payloads = _build_item_payloads(final_events, now, {sid: rt.config for sid, rt in runtime_map.items()})
            write_res = store.write_items(payloads)
            stats["persisted_items"] = write_res.get("upserted", len(payloads))

            health_updates: list[dict] = []
            for rt in active:
                sid = rt.config.id
                rep = reports.get(sid)
                errs = rep.errors if rep else []
                fetched = rep.fetched if rep else 0
                failures = (rt.consecutive_failures + 1) if errs else 0
                if failures >= 24:
                    health = "paused"
                elif failures >= 3:
                    health = "degraded"
                else:
                    health = "ok"
                rt.state.extra["last_fetched_at"] = _iso(now)
                rt.state.extra = _json_safe(rt.state.extra)
                health_updates.append(
                    {
                        "source_id": sid,
                        "health": health,
                        "consecutive_failures": failures,
                        "last_success_at": None if errs else finished_iso,
                        "last_error": (errs[0][:500] if errs else None),
                        "last_item_at": finished_iso if fetched > 0 else None,
                        "state": {
                            "etag": rt.state.etag,
                            "last_modified": rt.state.last_modified,
                            "last_external_id": rt.state.last_external_id,
                            "last_published_at": _iso(rt.state.last_published_at),
                            "extra": rt.state.extra,
                        },
                    }
                )
            store.update_source_health(health_updates)
            usage = client_llm.usage
            failed_sources = [sid for sid, r in reports.items() if r.errors]
            run_status = "success" if not failed_sources else ("partial" if raw_items else "failed")
            store.write_run(
                {
                    "id": run_id,
                    "started_at": started_iso,
                    "finished_at": finished_iso,
                    "status": run_status,
                    "stats": stats,
                    "llm_tokens": int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0)),
                    "error": None,
                }
            )
        except StoreError as exc:
            stats["persist_error"] = str(exc)
            if verbose:
                print(f"[!] 写入 Worker 失败: {exc}", file=sys.stderr)

    outcome = RunOutcome(
        events=final_events,
        source_reports=[reports[rt.config.id] for rt in active if rt.config.id in reports],
        stats=stats,
        llm_usage=dict(client_llm.usage),
        elapsed_sec=elapsed,
    )
    if print_results:
        render_outcome(outcome, llm_settings.model)
    if save_json:
        _save_json(outcome, save_json)
        print(f"\n已保存 JSON: {save_json}", file=sys.stderr)
    return outcome


def _flag_counts(events: list[Event]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for ev in events:
        if ev.summary:
            for f in ev.summary.flags:
                key = f.split(":")[0]
                counts[key] = counts.get(key, 0) + 1
    return counts


def _event_to_dict(ev: Event) -> dict[str, Any]:
    p = ev.primary
    s = ev.summary
    return {
        "title": s.title_zh if s else p.title,
        "summary": s.summary_zh if s else "",
        "detail": s.detail_zh if s else "",
        "highlights": s.highlights if s else [],
        "tag": s.tag if s else "",
        "importance": s.importance if s else None,
        "entities": s.entities if s else [],
        "confidence": s.confidence if s else None,
        "score": ev.score,
        "source": {"id": p.source_id, "name": ev.source_name, "tier": ev.tier, "url": p.url},
        "published_at": _iso_beijing(p.published_at),
        "raw_title": p.title,
        "images": list(p.images or []),
        "related": [r.model_dump(mode="json") for r in ev.related],
        "status": s.status if s else "missing",
        "flags": s.flags if s else [],
        "metrics": p.metrics,
    }


def _save_json(outcome: RunOutcome, path: str) -> None:
    target = Path(path)
    if not target.is_absolute():
        target = PROJECT_ROOT / target
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": utcnow().isoformat(),
        "stats": outcome.stats,
        "llm_usage": outcome.llm_usage,
        "items": [_event_to_dict(ev) for ev in outcome.events],
        "source_reports": [r.__dict__ for r in outcome.source_reports],
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def render_outcome(outcome: RunOutcome, model: str) -> None:
    out = sys.stdout
    st = outcome.stats
    mode_label = "persist → Worker/D1" if st.get("mode") == "persist" else "dry-run，未写入数据库"
    print("\n" + "=" * 72, file=out)
    print(f"  AI Daily · 运行结果（{mode_label}）", file=out)
    print("=" * 72, file=out)
    dropped = ", ".join(f"{k}={v}" for k, v in st.get("dropped", {}).items()) or "无"
    print(
        f"采集 {st['raw_fetched']} 条 → 清洗 {st['cleaned']} 条 → 去重聚合 {st['events_final']} 个事件 → "
        f"入摘要 {st['selected_for_summary']} 条 → 输出 {st['final']} 条",
        file=out,
    )
    print(f"正文补全（抓取原文/README）: {st.get('enriched', 0)} 条", file=out)
    cross = st.get("cross_run_dropped") or {}
    if any(cross.values()):
        print("跨轮去重（与 D1 最近 72h 比对）: " + ", ".join(f"{k}={v}" for k, v in cross.items() if v), file=out)
    if st.get("skipped") == "no_due_sources":
        print("本轮无到期信源，已跳过。", file=out)
        return
    if st.get("mode") == "persist":
        if st.get("persist_error"):
            print(f"数据库写入失败: {st['persist_error']}", file=out)
        else:
            print(f"已写入 D1: {st.get('persisted_items', 0)} 条条目；运行 ID: {st.get('run_id')}", file=out)
    print(
        f"过滤: {dropped} | LLM 判定同事件: 询问 {st['llm_dedup_pairs']} 对, 合并 {st['llm_dedup_merged']} 次 | "
        f"摘要 fallback: {st['fallback_count']}",
        file=out,
    )
    usage = outcome.llm_usage
    print(
        f"耗时 {outcome.elapsed_sec:.1f}s | 模型 {model} | LLM 调用 {usage.get('calls', 0)} 次"
        f"（错误 {usage.get('errors', 0)}），tokens 入 {usage.get('prompt_tokens', 0)} / 出 {usage.get('completion_tokens', 0)}",
        file=out,
    )
    flags = st.get("flag_counts") or {}
    if flags:
        print("质量标记: " + ", ".join(f"{k}={v}" for k, v in flags.items()), file=out)
    fallbacks = {k: v for k, v in (st.get("fetch_fallbacks") or {}).items() if k in ("curl_cffi", "browser") and v}
    if fallbacks:
        print("反爬回退: " + ", ".join(f"{k}={v}" for k, v in fallbacks.items()), file=out)

    seen_errs: set[str] = set()
    errors: list[tuple[str, str]] = []
    for r in outcome.source_reports:
        for e in r.errors:
            key = f"{r.source_id}:{e}"
            if key in seen_errs:
                continue
            seen_errs.add(key)
            errors.append((r.source_id, e))
    if errors:
        print(f"\n-- 信源错误（{len(errors)}）--", file=out)
        for sid, e in errors:
            print(f"  ! {sid}: {e[:140]}", file=out)

    print("", file=out)
    if not outcome.events:
        print("（无输出条目）", file=out)
        return
    for i, ev in enumerate(outcome.events, 1):
        s = ev.summary
        if s is None:
            continue
        print(f"#{i:02d} [score {ev.score:.1f} | imp {s.importance}] #{s.tag} · {ev.primary.source_id} · {ev.source_name} (T{ev.tier})", file=out)
        print(f"    标题: {s.title_zh}", file=out)
        print(f"    摘要: {s.summary_zh}", file=out)
        print(f"    正文: {s.detail_zh}", file=out)
        if s.highlights:
            print(f"    高亮: {' / '.join(s.highlights)}", file=out)
        print(f"    链接: {ev.primary.url}", file=out)
        if ev.related:
            rel = ", ".join(f"{r.source_name}" for r in ev.related)
            print(f"    关联: {len(ev.related)} 条（{rel}）", file=out)
        if s.flags:
            print(f"    标记: {', '.join(s.flags)} (status={s.status}, conf={s.confidence:.2f})", file=out)
        print("", file=out)
