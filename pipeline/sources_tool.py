"""信源 YAML 的文本级增删改（保留注释与顺序；对应详案 3.3 入口①/②）。"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from pipeline.config import SOURCE_ID_RE, SOURCES_PATH, ConfigError, validate_source_dict


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def _validate_file(path: Path) -> None:
    from pipeline.config import load_sources_file

    load_sources_file(path)  # 失败抛 ConfigError


def _find_block(lines: list[str], source_id: str) -> tuple[int, int]:
    """定位 sources 列表里某个 `  - id: xxx` 块的行区间 [start, end)。"""
    pattern = re.compile(rf"^  - id:\s*[\"']?{re.escape(source_id)}[\"']?\s*(#.*)?$")
    start = None
    for i, line in enumerate(lines):
        if pattern.match(line):
            start = i
            break
    if start is None:
        raise ConfigError(f"在 sources.yaml 中找不到信源: {source_id}")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if re.match(r"^  - id:", lines[j]):
            end = j
            break
    # 不吞掉下一个块前面的空行和注释
    while end - 1 > start and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return start, end


def add_source(entry: dict, path: Path | None = None) -> None:
    from pipeline.adapters import ADAPTERS

    cfg_path = path or SOURCES_PATH
    sid = entry.get("id", "")
    if not isinstance(sid, str) or not SOURCE_ID_RE.match(sid):
        raise ConfigError("id 必填，且只能包含小写字母/数字/下划线")

    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    existing_ids = {s.get("id") for s in (data.get("sources") or []) if isinstance(s, dict)}
    if sid in existing_ids:
        raise ConfigError(f"信源 id 已存在: {sid}")

    defaults = data.get("defaults") or {}
    merged = dict(entry)
    for key in ("enabled", "fetch_interval_min", "timeout_sec", "max_items_per_run"):
        if key not in merged and key in defaults:
            merged[key] = defaults[key]
    errors = validate_source_dict(merged, set(ADAPTERS.keys()))
    if errors:
        raise ConfigError("新增信源校验失败:\n  " + "\n  ".join(errors))

    dumped = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False, default_flow_style=False).splitlines()
    block = ["  - " + dumped[0]] + ["    " + line for line in dumped[1:]]
    lines = _read_lines(cfg_path)
    while lines and not lines[-1].strip():
        lines.pop()
    lines.append("")
    lines.extend(block)
    original = cfg_path.read_text(encoding="utf-8")
    _write_lines(cfg_path, lines)
    try:
        _validate_file(cfg_path)
    except ConfigError:
        cfg_path.write_text(original, encoding="utf-8")
        raise


def set_enabled(source_id: str, enabled: bool, path: Path | None = None) -> None:
    cfg_path = path or SOURCES_PATH
    lines = _read_lines(cfg_path)
    start, end = _find_block(lines, source_id)
    value = "true" if enabled else "false"
    changed = False
    for i in range(start, end):
        m = re.match(r"^(\s*enabled:\s*)(true|false)(.*)$", lines[i])
        if m:
            lines[i] = f"{m.group(1)}{value}{m.group(3)}"
            changed = True
            break
    if not changed:
        insert_at = start + 1
        for i in range(start, end):
            if re.match(r"^    type:", lines[i]):
                insert_at = i + 1
                break
        lines.insert(insert_at, f"    enabled: {value}")
    original = cfg_path.read_text(encoding="utf-8")
    _write_lines(cfg_path, lines)
    try:
        _validate_file(cfg_path)
    except ConfigError:
        cfg_path.write_text(original, encoding="utf-8")
        raise


def remove_source(source_id: str, path: Path | None = None) -> None:
    cfg_path = path or SOURCES_PATH
    lines = _read_lines(cfg_path)
    start, end = _find_block(lines, source_id)
    del lines[start:end]
    # 清理连续空行
    cleaned: list[str] = []
    for line in lines:
        if not line.strip() and cleaned and not cleaned[-1].strip():
            continue
        cleaned.append(line)
    original = cfg_path.read_text(encoding="utf-8")
    _write_lines(cfg_path, cleaned)
    try:
        _validate_file(cfg_path)
    except ConfigError:
        cfg_path.write_text(original, encoding="utf-8")
        raise
