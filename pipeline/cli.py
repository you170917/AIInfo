from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

import httpx

from pipeline.adapters import ADAPTERS, RunContext
from pipeline.clean import clean_item
from pipeline.config import (
    ConfigError,
    XProviderConfig,
    load_dotenv,
    load_pipeline_config,
    load_sources_file,
    load_tags_file,
)
from pipeline.models import SourceState
from pipeline.run import run_pipeline
from pipeline.sources_tool import add_source, remove_source, set_enabled


def _cmd_run(args: argparse.Namespace) -> int:
    only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    if args.limit is not None and args.limit <= 0:
        print("--limit 必须为正整数", file=sys.stderr)
        return 2
    try:
        outcome = run_pipeline(
            only=only,
            dry_run=args.dry_run,
            print_results=not args.no_print,
            no_llm_dedup=args.no_llm_dedup,
            limit=args.limit,
            save_json=args.save_json,
            ignore_interval=args.ignore_interval,
            verbose=not args.quiet,
        )
    except (ConfigError, RuntimeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    if outcome.stats.get("persist_error"):
        return 1
    return 0


def _cmd_sources_list(_args: argparse.Namespace) -> int:
    sf = load_sources_file()
    print(f"{'id':<22} {'type':<16} {'T':<2} {'on':<3} {'vendor':<14} name")
    print("-" * 88)
    for s in sf.sources:
        print(f"{s.id:<22} {s.type:<16} {s.tier:<2} {'Y' if s.enabled else 'N':<3} {(s.vendor or '-'):<14} {s.name}")
    enabled = sum(1 for s in sf.sources if s.enabled)
    print(f"\n共 {len(sf.sources)} 个信源，启用 {enabled} 个；x_provider.type={sf.x_provider.type}")
    return 0


def _cmd_sources_validate(_args: argparse.Namespace) -> int:
    sf = load_sources_file()
    tags = load_tags_file()
    load_pipeline_config()
    enabled = [s.id for s in sf.sources if s.enabled]
    print(f"OK: sources.yaml 合法（{len(sf.sources)} 个信源，启用 {len(enabled)} 个）")
    print(f"OK: tags.yaml 合法（{len(tags.enabled_keys())} 个标签: {', '.join(tags.enabled_keys())}）")
    print("OK: pipeline.yaml 合法")
    return 0


def _cmd_sources_test(args: argparse.Namespace) -> int:
    load_dotenv()
    sf = load_sources_file()
    src = sf.by_id(args.source_id)
    if src is None:
        print(f"找不到信源: {args.source_id}", file=sys.stderr)
        return 1
    cfg = load_pipeline_config()
    adapter = ADAPTERS.get(src.type)
    if adapter is None:
        print(f"未知适配器类型: {src.type}", file=sys.stderr)
        return 1
    state = SourceState(source_id=src.id)
    with httpx.Client(
        headers={"User-Agent": cfg.http.user_agent}, follow_redirects=True, timeout=cfg.http.timeout_sec
    ) as client:
        ctx = RunContext(client=client, config=cfg, x_provider_config=sf.x_provider or XProviderConfig())
        try:
            result = adapter.fetch(src, state, ctx)
        except Exception as exc:
            print(f"采集异常: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    print(f"[{src.id}] {src.name} ({src.type}, T{src.tier}, enabled={src.enabled})")
    print(f"抓取 {len(result.items)} 条，错误 {len(result.errors)} 个")
    for err in result.errors:
        print(f"  ! {err}")
    for i, raw in enumerate(result.items[: args.limit], 1):
        item = clean_item(raw)
        print(f"\n#{i} {item.title}")
        print(f"   链接: {item.url}")
        print(f"   时间: {item.published_at.isoformat() if item.published_at else '未知'}{' (估算)' if item.time_estimated else ''}")
        print(f"   语言: {item.language} | 指标: {item.metrics}")
        snippet = (item.content_text or "").replace("\n", " ")[:160]
        print(f"   正文: {snippet}{'…' if len(item.content_text) > 160 else ''}")
    print("\n新状态:", result.state.model_dump_json(exclude={"extra"}))
    return 0


def _cmd_sources_add(args: argparse.Namespace) -> int:
    entry: dict = {"id": args.id, "name": args.name, "type": args.type, "tier": args.tier}
    if args.url:
        entry["url"] = args.url
    if args.handle:
        entry["handle"] = args.handle
    if args.vendor:
        entry["vendor"] = args.vendor
    if args.interval:
        entry["fetch_interval_min"] = args.interval
    if args.max_items:
        entry["max_items_per_run"] = args.max_items
    if args.disabled:
        entry["enabled"] = False
    try:
        add_source(entry)
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(f"已新增信源 {args.id} 到 config/sources.yaml")
    if args.type == "html":
        print("提示: html 类型还需要在 sources.yaml 中补充 parser 选择器（list_selector 等）。")
    return 0


def _cmd_sources_toggle(args: argparse.Namespace, enabled: bool) -> int:
    try:
        set_enabled(args.source_id, enabled)
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(f"已{'启用' if enabled else '停用'}信源: {args.source_id}")
    return 0


def _cmd_sources_remove(args: argparse.Namespace) -> int:
    try:
        remove_source(args.source_id)
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(f"已从 config/sources.yaml 删除信源: {args.source_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m pipeline", description="AI Daily 数据管线（M0）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="运行一轮管线（M0 为本地 dry-run，只打印不写库）")
    p_run.add_argument("--only", help="只跑指定 source_id（逗号分隔），可指定已停用的源用于测试")
    p_run.add_argument("--dry-run", action="store_true", help="只预览不写库（配置了 WORKER_BASE_URL/INTERNAL_TOKEN 时默认写库）")
    p_run.add_argument("--print", dest="print_flag", action="store_true", help="打印结果（默认即打印）")
    p_run.add_argument("--no-print", action="store_true", help="不打印结果")
    p_run.add_argument("--ignore-interval", action="store_true", help="忽略 fetch_interval_min，强制抓取所有启用信源")
    p_run.add_argument("--no-llm-dedup", action="store_true", help="跳过 LLM 跨语言同事件判定")
    p_run.add_argument("--limit", type=int, default=None, help="本轮最多处理的事件条数（不超过全局上限）")
    p_run.add_argument("--save-json", default=None, help="把结果另存为 JSON 文件")
    p_run.add_argument("--quiet", action="store_true", help="不打印阶段进度到 stderr")
    p_run.set_defaults(func=_cmd_run)

    p_src = sub.add_parser("sources", help="信源管理（增删/启停/校验/试抓）")
    src_sub = p_src.add_subparsers(dest="src_cmd", required=True)
    src_sub.add_parser("list", help="列出全部信源").set_defaults(func=_cmd_sources_list)
    src_sub.add_parser("validate", help="校验 sources/tags/pipeline 配置").set_defaults(func=_cmd_sources_validate)
    p_test = src_sub.add_parser("test", help="单独试抓一个信源（不调用 LLM）")
    p_test.add_argument("source_id")
    p_test.add_argument("--limit", type=int, default=5)
    p_test.set_defaults(func=_cmd_sources_test)
    p_add = src_sub.add_parser("add", help="新增信源到 config/sources.yaml")
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--type", required=True, choices=sorted(ADAPTERS.keys()))
    p_add.add_argument("--url")
    p_add.add_argument("--handle")
    p_add.add_argument("--vendor")
    p_add.add_argument("--tier", type=int, choices=[0, 1, 2, 3], default=2)
    p_add.add_argument("--interval", type=int, help="fetch_interval_min")
    p_add.add_argument("--max-items", type=int, help="max_items_per_run")
    p_add.add_argument("--disabled", action="store_true", help="新增后默认停用")
    p_add.set_defaults(func=_cmd_sources_add)
    for cmd, fn, enabled in (
        ("disable", _cmd_sources_toggle, False),
        ("enable", _cmd_sources_toggle, True),
    ):
        p_t = src_sub.add_parser(cmd, help=f"{'启用' if enabled else '停用'}信源（写回 sources.yaml）")
        p_t.add_argument("source_id")
        p_t.set_defaults(func=lambda a, _en=enabled: fn(a, _en))
    p_rm = src_sub.add_parser("remove", help="从 config/sources.yaml 删除信源")
    p_rm.add_argument("source_id")
    p_rm.set_defaults(func=_cmd_sources_remove)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
