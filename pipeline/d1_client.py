"""与 Cloudflare Worker 内部 API 通信的存储客户端（M2）。"""

from __future__ import annotations

import httpx

from pipeline.config import env


class StoreError(RuntimeError):
    pass


class WorkerStore:
    def __init__(self, base_url: str, internal_token: str, timeout: float = 45.0) -> None:
        self.base = base_url.rstrip("/")
        self.internal_token = internal_token
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.internal_token}", "Accept": "application/json"}
        try:
            resp = httpx.request(
                method, f"{self.base}{path}", json=payload, headers=headers, timeout=self.timeout
            )
        except httpx.HTTPError as exc:
            raise StoreError(f"Worker 请求失败 {path}: {type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise StoreError(f"Worker HTTP {resp.status_code} {path}: {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise StoreError(f"Worker 返回非 JSON {path}: {resp.text[:200]}") from exc

    def sync_sources(self, sources: list[dict]) -> dict:
        return self._request("POST", "/api/internal/sources/sync", {"sources": sources})

    def list_sources(self) -> dict:
        return self._request("GET", "/api/internal/sources")

    def recent_items(self, hours: int = 72, limit: int = 600) -> list[dict]:
        """读取最近已入库条目，用于跨轮次去重。"""
        data = self._request("GET", f"/api/internal/items/recent?hours={int(hours)}&limit={int(limit)}")
        return list(data.get("items") or [])

    def write_items(self, items: list[dict]) -> dict:
        if not items:
            return {"upserted": 0}
        return self._request("POST", "/api/internal/items/batch", {"items": items})

    def write_run(self, run: dict) -> dict:
        return self._request("POST", "/api/internal/runs", run)

    def update_source_health(self, updates: list[dict]) -> dict:
        if not updates:
            return {"ok": True, "updated": 0}
        return self._request("POST", "/api/internal/source-health", {"updates": updates})


def store_from_env() -> WorkerStore | None:
    base = env("WORKER_BASE_URL") or env("API_BASE_URL")
    token = env("INTERNAL_TOKEN")
    if not base or not token:
        return None
    return WorkerStore(base, token)
