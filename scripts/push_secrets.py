"""把本地 .env / output/deploy-secrets.json 中的配置写入 GitHub Actions Secrets。

用法（在项目根目录）：
    python scripts/push_secrets.py                      # 写入已有变量
    python scripts/push_secrets.py --worker-url https://ai-daily-api.xxx.workers.dev

需要本机已登录 gh CLI（gh auth login）。不会打印任何密钥明文。
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
SECRETS_PATH = ROOT / "output" / "deploy-secrets.json"
DEFAULT_REPO = "you170917/AIInfo"


def load_env(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        result[k.strip()] = v.strip().strip('"').strip("'")
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=None, help="owner/repo，默认读取 .env 的 GITHUB_REPOSITORY")
    parser.add_argument("--worker-url", default=None, help="Cloudflare Worker 地址")
    args = parser.parse_args()

    env = load_env(ENV_PATH)
    SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        tokens = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
    except Exception:
        tokens = {}
    tokens.setdefault("INTERNAL_TOKEN", secrets.token_urlsafe(32))
    tokens.setdefault("ADMIN_TOKEN", secrets.token_urlsafe(32))
    SECRETS_PATH.write_text(json.dumps(tokens, ensure_ascii=False, indent=2), encoding="utf-8")

    repo = args.repo
    if not repo:
        raw_repo = env.get("GITHUB_REPOSITORY", "")
        repo = raw_repo.rstrip("/").split("/")[-2] + "/" + raw_repo.rstrip("/").split("/")[-1] if raw_repo else DEFAULT_REPO

    worker_url = args.worker_url or env.get("WORKER_BASE_URL", "").strip()
    secrets_map: dict[str, str] = {
        "LLM_API_KEY": env.get("LLM_API_KEY") or env.get("DEEPSEEK_API_KEY", ""),
        "LLM_BASE_URL": env.get("LLM_BASE_URL") or env.get("BASE_URL_OPENAI", ""),
        "LLM_MODEL": env.get("LLM_MODEL") or env.get("MODEL", ""),
        "SOCIALDATA_API_KEY": env.get("SOCIALDATA_API_KEY", ""),
        "TWITTRAPI_API_KEY": env.get("TWITTRAPI_API_KEY", ""),
        "XFEEDAPI_API_KEY": env.get("XFEEDAPI_API_KEY", ""),
        "INTERNAL_TOKEN": tokens["INTERNAL_TOKEN"],
        "ADMIN_TOKEN": tokens["ADMIN_TOKEN"],
    }
    if worker_url:
        secrets_map["WORKER_BASE_URL"] = worker_url.rstrip("/")

    failed = 0
    for name, value in secrets_map.items():
        if not value:
            print(f"SKIP {name} (empty)")
            continue
        proc = subprocess.run(
            ["gh", "secret", "set", name, "-R", repo],
            input=value,
            text=True,
            capture_output=True,
        )
        if proc.returncode == 0:
            print(f"OK   {name}")
        else:
            failed += 1
            print(f"FAIL {name}: {proc.stderr.strip()[:160]}")
    print(f"repo={repo} worker_url={'set' if worker_url else 'NOT SET'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
