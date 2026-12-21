"""标签枚举配置管理与 CLI（`python -m pipeline.tags ...`，对应详案 3.6）。"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

from pipeline.config import TAGS_PATH, ConfigError, load_tags_file, validate_tags_dict


def _read(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _write_checked(path: Path, lines: list[str], original: str) -> None:
    text = "\n".join(lines).rstrip("\n") + "\n"
    data = yaml.safe_load(text) or {}
    errors = validate_tags_dict(data)
    if errors:
        path.write_text(original, encoding="utf-8")
        raise ConfigError("标签配置校验失败:\n  " + "\n  ".join(errors))
    path.write_text(text, encoding="utf-8")


def _tag_line_index(lines: list[str], key: str) -> int:
    pattern = re.compile(rf"^\s*-\s*\{{[^}}]*\bkey:\s*[\"']?{re.escape(key)}[\"']?\s*[,}}]")
    for i, line in enumerate(lines):
        if pattern.match(line) and not line.lstrip().startswith("#"):
            return i
    raise ConfigError(f"找不到标签: {key}")


def add_tag(key: str, desc: str = "", fallback: bool = False, path: Path | None = None) -> None:
    key = key.strip()
    if not key:
        raise ConfigError("标签 key 不能为空")
    cfg_path = path or TAGS_PATH
    original = cfg_path.read_text(encoding="utf-8")
    lines = _read(cfg_path)
    safe_desc = desc.replace('"', '\\"')
    fallback_part = ", fallback: true" if fallback else ""
    new_line = f'  - {{ key: "{key}", desc: "{safe_desc}", enabled: true{fallback_part} }}'
    if fallback:
        # 新 fallback 标签加入前，需要旧 fallback 让位（由用户显式处理）
        for line in lines:
            if "fallback: true" in line and key not in line:
                raise ConfigError("已存在 fallback 标签；如确需更换，请先在 tags.yaml 中手动调整")
    insert_at = len(lines)
    for i, line in enumerate(lines):
        if re.match(r"^aliases\s*:", line):
            insert_at = i
            break
    # 插在标签列表最后一个标签行之后
    last_tag = None
    for i in range(min(insert_at, len(lines))):
        if lines[i].lstrip().startswith("- {") and "key:" in lines[i]:
            last_tag = i
    if last_tag is not None:
        lines.insert(last_tag + 1, new_line)
    else:
        lines.insert(insert_at, new_line)
    _write_checked(cfg_path, lines, original)


def set_tag_enabled(key: str, enabled: bool, path: Path | None = None) -> None:
    cfg_path = path or TAGS_PATH
    original = cfg_path.read_text(encoding="utf-8")
    lines = _read(cfg_path)
    idx = _tag_line_index(lines, key)
    new_line = re.sub(r"enabled:\s*(true|false)", f"enabled: {'true' if enabled else 'false'}", lines[idx])
    if new_line == lines[idx] and f"enabled: {'true' if enabled else 'false'}" not in lines[idx]:
        new_line = lines[idx].rstrip().rstrip("}") + f", enabled: {'true' if enabled else 'false'} }}"
    lines[idx] = new_line
    _write_checked(cfg_path, lines, original)


def remove_tag(key: str, path: Path | None = None) -> None:
    cfg_path = path or TAGS_PATH
    original = cfg_path.read_text(encoding="utf-8")
    lines = _read(cfg_path)
    idx = _tag_line_index(lines, key)
    del lines[idx]
    _write_checked(cfg_path, lines, original)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="python -m pipeline.tags", description="标签枚举管理（config/tags.yaml）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="列出全部标签")
    sub.add_parser("validate", help="校验 tags.yaml")
    p_add = sub.add_parser("add", help="新增标签")
    p_add.add_argument("key")
    p_add.add_argument("--desc", default="")
    p_add.add_argument("--fallback", action="store_true", help="设为兜底标签（需先停用旧 fallback）")
    for cmd in ("disable", "enable", "remove"):
        p = sub.add_parser(cmd)
        p.add_argument("key")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "list":
            tags = load_tags_file()
            for t in tags.tags:
                flags = []
                if t.fallback:
                    flags.append("fallback")
                if not t.enabled:
                    flags.append("disabled")
                flag_str = f" [{'/'.join(flags)}]" if flags else ""
                print(f"{t.key:<8} {t.desc}{flag_str}")
            if tags.aliases:
                print("aliases:", ", ".join(f"{k}->{v}" for k, v in tags.aliases.items()))
        elif args.cmd == "validate":
            tags = load_tags_file()
            print(f"OK: {len(tags.enabled_keys())} 个启用标签: {', '.join(tags.enabled_keys())}")
        elif args.cmd == "add":
            add_tag(args.key, args.desc, args.fallback)
            print(f"已新增标签: {args.key}")
        elif args.cmd == "disable":
            set_tag_enabled(args.key, False)
            print(f"已停用标签: {args.key}（历史数据保留）")
        elif args.cmd == "enable":
            set_tag_enabled(args.key, True)
            print(f"已启用标签: {args.key}")
        elif args.cmd == "remove":
            remove_tag(args.key)
            print(f"已删除标签: {args.key}（建议先确认没有历史数据引用，或改用 disable）")
    except ConfigError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
