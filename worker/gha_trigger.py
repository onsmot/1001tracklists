"""Optional GitHub Actions ``workflow_dispatch`` trigger invoked by the VPS scheduler.

Allows the VPS (which stays online 24/7 with accurate clocks) to kick off the
stateless GitHub Actions Collector/Enricher without relying on Cloudflare Cron.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


def get_gha_dispatch_config() -> dict[str, str] | None:
    """Return GitHub dispatch credentials from env, or ``None`` if unconfigured."""
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPO") or "").strip()
    if not token or not repo or "/" not in repo:
        return None
    workflow_file = (os.environ.get("GITHUB_WORKFLOW_FILE") or "setcast-collector.yml").strip()
    branch = (os.environ.get("GITHUB_BRANCH") or "main").strip()
    return {
        "token": token,
        "repo": repo,
        "workflow_file": workflow_file,
        "branch": branch,
    }


def trigger_gha_collector(max_enqueue: int = 8, timeout_s: float = 15.0) -> bool:
    """Dispatch the stateless GitHub Actions collector/enricher workflow.

    Returns ``True`` when GitHub accepts the dispatch request (HTTP 204).
    """
    cfg = get_gha_dispatch_config()
    if not cfg:
        return False
    url = f"https://api.github.com/repos/{cfg['repo']}/actions/workflows/{cfg['workflow_file']}/dispatches"
    body = json.dumps(
        {
            "ref": cfg["branch"],
            "inputs": {
                "max_enqueue": str(max(1, min(30, int(max_enqueue)))),
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {cfg['token']}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "SetCast-VPS/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        print(f"[ghaTrigger] GitHub dispatch returned HTTP {exc.code}")
        return False
    except Exception as exc:
        print(f"[ghaTrigger] GitHub dispatch failed: {exc}")
        return False
