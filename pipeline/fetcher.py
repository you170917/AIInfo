"""抓取层反爬增强：随机浏览器请求头 + curl_cffi TLS 指纹回退 + Playwright 无头浏览器回退。

设计原则：
- 默认请求用 httpx，但每次/每轮重试使用随机且一致的浏览器画像（UA、Accept、sec-ch-ua、sec-fetch-* 等）。
- 遇到 403/429/503/Cloudflare 验证页时：
    1) 先用 curl_cffi 模拟浏览器 TLS/HTTP2 指纹重试（轻量，适合 RSS/HTML）；
    2) 若请求允许浏览器渲染（HTML 列表页/详情页/正文补全），再启动无头 Chromium 渲染页面（能执行 JS 验证）；
    3) 仍失败则按退避重试并更换画像。
- 所有回退均为渐进增强：依赖缺失或浏览器启动失败时自动退回普通请求，不阻塞管线。
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
from typing import Any

import httpx

# 常见桌面浏览器画像（2025-2026 版本号；字段保持自洽，避免 https 下 sec-ch-ua 与 UA 冲突）
_PROFILES: list[dict[str, str]] = [
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    },
    {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="135", "Google Chrome";v="135", "Not.A/Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    },
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36 Edg/136.0.0.0",
        "sec-ch-ua": '"Chromium";v="136", "Microsoft Edge";v="136", "Not.A/Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    },
    {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:134.0) Gecko/20100101 Firefox/134.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    },
    {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Safari/605.1.15",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    },
]

BLOCK_STATUS = {403, 429, 503, 520, 521, 522, 523, 524, 525}
BLOCK_MARKERS = (
    "just a moment",
    "checking your browser",
    "cf-chl",
    "cf-browser-verification",
    "attention required",
    "enable javascript and cookies",
    "verify you are human",
    "captcha-delivery",
    "challenge-platform",
    "access denied",
)


def bump(stats: dict[str, int] | None, key: str, n: int = 1) -> None:
    if stats is None:
        return
    try:
        stats[key] = int(stats.get(key, 0)) + n
    except Exception:
        pass


def pick_profile() -> dict[str, str]:
    return dict(random.choice(_PROFILES))


def build_headers(extra: dict[str, str] | None = None, *, enabled: bool = True, referer: str | None = None) -> dict[str, str]:
    """生成浏览器画像请求头；调用方传入的 headers 优先（如 If-None-Match/Authorization）。"""
    headers: dict[str, str] = {}
    if enabled:
        headers.update(pick_profile())
        headers.setdefault("Sec-Fetch-Dest", "document")
        headers.setdefault("Sec-Fetch-Mode", "navigate")
        headers.setdefault("Sec-Fetch-Site", "same-origin" if referer else "none")
        headers.setdefault("Sec-Fetch-User", "?1")
        headers.setdefault("Upgrade-Insecure-Requests", "1")
        headers.setdefault("DNT", "1")
        headers.setdefault("Connection", "keep-alive")
    if referer:
        headers["Referer"] = referer
    if extra:
        # 调用方显式提供的头覆盖随机画像（例如 API 的 Accept / Authorization / 条件请求）
        for k, v in extra.items():
            if v is None:
                continue
            headers[k] = v
    return headers


def _has_auth(headers: dict[str, str] | None) -> bool:
    if not headers:
        return False
    return any(k.lower() in ("authorization", "x-api-key", "x-internal-token") for k in headers)


def is_blocked_response(resp: httpx.Response) -> bool:
    status = getattr(resp, "status_code", 0)
    if status in BLOCK_STATUS:
        return True
    if status >= 400:
        return False
    ctype = (resp.headers.get("content-type") or "").lower()
    # RSS/Atom/JSON 正常内容不做页面文案检测（正文里可能恰好出现 "access denied" 等词）
    if any(t in ctype for t in ("rss", "atom", "xml", "json")):
        return False
    if ctype and "html" not in ctype and "text" not in ctype:
        return False
    try:
        text = resp.text[:6000].lower()
    except Exception:
        return False
    # 强特征：Cloudflare/JS 验证页
    if any(m in text for m in BLOCK_MARKERS[:6]):
        return True
    # 弱特征只在很短页面（验证页通常很小）中判定，避免误伤正常文章
    if len(text) < 2500 and any(m in text for m in BLOCK_MARKERS[6:]):
        return True
    return False


def _to_httpx_response(status: int, headers: dict[str, str], content: bytes, url: str) -> httpx.Response:
    h = {str(k): str(v) for k, v in (headers or {}).items()}
    h.pop("content-encoding", None)
    h.pop("content-length", None)
    h.pop("transfer-encoding", None)
    req = httpx.Request("GET", url)
    return httpx.Response(status_code=int(status), headers=h, content=content, request=req)


_BROWSER_MANAGED_HEADERS = {
    "user-agent", "accept", "accept-language", "accept-encoding", "sec-ch-ua", "sec-ch-ua-mobile",
    "sec-ch-ua-platform", "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user",
    "upgrade-insecure-requests", "dnt", "connection", "referer", "host",
}


def _chrome_profile_headers(extra: dict[str, str] | None = None, referer: str | None = None) -> dict[str, str]:
    profile = next((dict(p) for p in _PROFILES if "Chrome/" in p.get("User-Agent", "")), dict(_PROFILES[0]))
    profile.setdefault("Sec-Fetch-Dest", "document")
    profile.setdefault("Sec-Fetch-Mode", "navigate")
    profile.setdefault("Sec-Fetch-Site", "same-origin" if referer else "none")
    profile.setdefault("Sec-Fetch-User", "?1")
    profile.setdefault("Upgrade-Insecure-Requests", "1")
    for k, v in (extra or {}).items():
        if v is None:
            continue
        if k.lower() in _BROWSER_MANAGED_HEADERS:
            if k.lower() == "accept":
                profile["Accept"] = v
            elif k.lower() == "referer":
                profile["Referer"] = v
            continue
        profile[k] = v
    if referer:
        profile["Referer"] = referer
    return profile


def curl_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> httpx.Response | None:
    """使用 curl_cffi 模拟真实 Chrome TLS/HTTP2 指纹发起 GET；未安装/全部失败返回 None。

    注意：传入的 headers 中浏览器画像字段会被忽略，统一使用与 curl_cffi impersonate=chrome 匹配的
    Chrome 请求头（UA/TLS 不一致反而更容易被风控识别），仅保留 Authorization/条件请求等调用方字段。
    """
    try:
        from curl_cffi import requests as cffi_requests
    except Exception:
        return None
    extra = headers or {}
    referer = extra.get("Referer") or extra.get("referer")
    last: httpx.Response | None = None
    for impersonate in ("chrome", "chrome124", "chrome120"):
        try:
            h = _chrome_profile_headers(extra, referer=referer)
            with cffi_requests.Session(impersonate=impersonate) as sess:
                r = sess.get(url, params=params, headers=h, timeout=timeout, allow_redirects=True)
                resp = _to_httpx_response(r.status_code, dict(r.headers), r.content, str(r.url))
            last = resp
            if not is_blocked_response(resp):
                return resp
        except Exception:
            continue
    return last


def browser_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    browser_timeout: float = 30.0,
) -> httpx.Response | None:
    """通过子进程启动无头 Chromium 渲染页面（Playwright）；失败/未安装返回 None。"""
    payload = {
        "url": url,
        "headers": headers or {},
        "timeout_ms": int(max(5.0, min(90.0, browser_timeout)) * 1000),
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pipeline.browser_fetch"],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            timeout=browser_timeout + 25,
            cwd=str(_project_root()),
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        out = json.loads((proc.stdout or b"").decode("utf-8", errors="replace").strip().splitlines()[-1])
    except Exception:
        return None
    if out.get("error") or "status" not in out or "html" not in out:
        return None
    final_url = str(out.get("url") or url)
    return _to_httpx_response(
        int(out.get("status") or 200),
        {"content-type": "text/html; charset=utf-8"},
        str(out["html"]).encode("utf-8"),
        final_url,
    )


def _project_root():
    from pipeline.config import PROJECT_ROOT

    return PROJECT_ROOT
