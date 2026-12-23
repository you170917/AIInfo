"""无头浏览器抓取子进程入口：stdin 接收 JSON {url, headers, timeout_ms}，stdout 输出 JSON {status,url,html}。

由 pipeline.fetcher.browser_get 调用；单独进程运行，避免 Playwright 同步 API 与管线线程池冲突。
"""

from __future__ import annotations

import json
import sys
import time


BLOCK_HINTS = ("just a moment", "checking your browser", "cf-chl", "attention required", "enable javascript and cookies")


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception as exc:
        print(json.dumps({"error": f"bad payload: {exc}"}))
        return
    url = str(payload.get("url") or "").strip()
    if not url:
        print(json.dumps({"error": "missing url"}))
        return
    headers = payload.get("headers") or {}
    timeout_ms = int(payload.get("timeout_ms") or 30000)

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        print(json.dumps({"error": f"playwright unavailable: {type(exc).__name__}: {exc}"}))
        return

    try:
        with sync_playwright() as p:
            launch_args = [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-first-run",
            ]
            browser = None
            # 优先使用系统已安装的 Chrome/Chromium（Actions ubuntu runner 自带，免安装浏览器与系统依赖），
            # 找不到时再回退到 Playwright 自带 Chromium。
            for channel in ("chrome", "chromium", None):
                try:
                    kwargs = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    browser = p.chromium.launch(**kwargs)
                    break
                except Exception:
                    browser = None
            if browser is None:
                print(json.dumps({"error": "no chromium/chrome browser available"}))
                return
            ua = headers.get("User-Agent")
            hdrs = {
                str(k): str(v)
                for k, v in headers.items()
                if str(k).lower() not in ("host", "content-length", "accept-encoding", "connection", "referer")
            }
            context_kwargs = {
                "viewport": {"width": 1366, "height": 900},
                "locale": "en-US",
                "java_script_enabled": True,
                "ignore_https_errors": True,
            }
            if ua:
                context_kwargs["user_agent"] = ua
            if hdrs:
                context_kwargs["extra_http_headers"] = hdrs
            context = browser.new_context(**context_kwargs)
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                "Object.defineProperty(navigator, 'languages', {get: () => ['en-US','en']});"
            )
            page = context.new_page()

            def _route(route):
                try:
                    rtype = route.request.resource_type
                    if rtype in ("image", "media", "font"):
                        route.abort()
                    else:
                        route.continue_()
                except Exception:
                    try:
                        route.continue_()
                    except Exception:
                        pass

            page.route("**/*", _route)
            referer = headers.get("Referer") or headers.get("referer")
            goto_kwargs = {"wait_until": "domcontentloaded", "timeout": timeout_ms}
            if referer:
                goto_kwargs["referer"] = referer
            resp = page.goto(url, **goto_kwargs)
            status = resp.status if resp is not None else 200

            # 给 JS 渲染 / Cloudflare 5 秒盾一点时间，若仍像验证页则最多再等 ~8s
            deadline = time.time() + min(8.0, max(2.0, timeout_ms / 1000.0 / 3.0))
            html = ""
            while True:
                try:
                    page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    pass
                html = page.content()
                low = html[:5000].lower()
                if not any(m in low for m in BLOCK_HINTS) or time.time() >= deadline:
                    break
                time.sleep(1.0)

            final_url = page.url
            context.close()
            browser.close()
            print(json.dumps({"status": status, "url": final_url, "html": html}, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))


if __name__ == "__main__":
    main()
