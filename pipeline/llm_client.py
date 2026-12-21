from __future__ import annotations

import json
import re
import threading
import time

import httpx

from pipeline.config import ResolvedLLM

CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMError(Exception):
    pass


def _extract_json(text: str) -> dict:
    """从模型输出中提取 JSON 对象（容忍代码块围栏 / 前后多余文本 / 尾逗号）。"""
    cleaned = CODE_FENCE_RE.sub("", (text or "").strip()).strip()
    candidates = [cleaned]
    # 提取第一个平衡的 {...}
    start = cleaned.find("{")
    if start != -1:
        depth = 0
        in_str = False
        escape = False
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(cleaned[start : i + 1])
                    break
    for cand in candidates:
        for attempt in (cand, re.sub(r",\s*([}\]])", r"\1", cand)):
            try:
                obj = json.loads(attempt)
                if isinstance(obj, dict):
                    return obj
            except (json.JSONDecodeError, TypeError):
                continue
    raise LLMError(f"无法解析为 JSON: {cleaned[:160]!r}")


class LLMClient:
    """OpenAI 兼容 /chat/completions 客户端（DeepSeek V4.1 Flash），带重试与用量记账。"""

    def __init__(
        self,
        settings: ResolvedLLM,
        *,
        timeout_sec: float = 90,
        json_mode: bool = True,
        max_retries: int = 1,
    ) -> None:
        self.settings = settings
        self.timeout_sec = timeout_sec
        self.json_mode = json_mode
        self.max_retries = max_retries
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0, "errors": 0}
        self._lock = threading.Lock()

    def _record(self, usage: dict | None, ok: bool) -> None:
        with self._lock:
            self.usage["calls"] += 1
            if not ok:
                self.usage["errors"] += 1
            if usage:
                self.usage["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                self.usage["completion_tokens"] += int(usage.get("completion_tokens") or 0)

    def chat_json(
        self,
        system: str,
        user: str,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict:
        if not self.settings.api_key:
            raise LLMError("缺少 LLM API Key（DEEPSEEK_API_KEY / LLM_API_KEY）")
        url = f"{self.settings.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict = {
            "model": model or self.settings.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": self.settings.temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.settings.max_output_tokens,
        }
        # 额外请求体参数（如 DeepSeek thinking disabled）
        for k, v in (self.settings.extra_body or {}).items():
            payload.setdefault(k, v)
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}

        last_err: Exception | None = None
        did_retry_no_json_mode = False
        for attempt in range(self.max_retries + 1):
            try:
                resp = httpx.post(url, json=payload, headers=headers, timeout=self.timeout_sec)
            except httpx.HTTPError as exc:
                last_err = LLMError(f"请求异常: {type(exc).__name__}: {exc}")
                time.sleep(2 * (attempt + 1))
                continue

            if resp.status_code == 400 and "response_format" in payload:
                # 模型/接口不支持 json_object：去掉后立即重试
                payload.pop("response_format", None)
                with self._lock:
                    self.json_mode = False
                if not did_retry_no_json_mode:
                    did_retry_no_json_mode = True
                    continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = LLMError(f"HTTP {resp.status_code}: {resp.text[:120]}")
                if attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                self._record(None, False)
                raise last_err
            if resp.status_code >= 400:
                self._record(None, False)
                raise LLMError(f"HTTP {resp.status_code}: {resp.text[:200]}")

            try:
                data = resp.json()
                choice = data["choices"][0]
                content = choice["message"]["content"]
                finish_reason = choice.get("finish_reason")
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                self._record(None, False)
                raise LLMError(f"响应格式异常: {exc}") from exc
            self._record(data.get("usage"), True)
            if finish_reason == "length" or not (content or "").strip():
                raise LLMError(f"输出不完整(finish_reason={finish_reason}, len={len(content or '')})")
            return _extract_json(content)

        self._record(None, False)
        raise last_err or LLMError("未知 LLM 错误")
