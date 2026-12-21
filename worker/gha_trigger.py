"""Optional GitHub Actions ``workflow_dispatch`` trigger invoked by the VPS scheduler.

Supports separate Worker 1 (``setcast-collector.yml``) and Worker 2
(``setcast-enricher.yml``) workflows so the VPS can dispatch them on demand
without relying on Cloudflare Cron.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any


def get_gha_dispatch_config(workflow_file_override: str | None = None) -> dict[str, str] | None:
    """Return GitHub dispatch credentials from env, or ``None`` if unconfigured."""
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPO") or "").strip()
    if not token or not repo or "/" not in repo:
        return None
    workflow_file = (
        (workflow_file_override or "").strip()
        or (os.environ.get("GITHUB_WORKFLOW_FILE") or "setcast-collector.yml").strip()
    )
    branch = (os.environ.get("GITHUB_BRANCH") or "main").strip()
    return {
        "token": token,
        "repo": repo,
        "workflow_file": workflow_file,
        "branch": branch,
    }


def _dispatch_workflow(workflow_file: str, inputs: dict[str, Any], timeout_s: float = 15.0) -> bool:
    cfg = get_gha_dispatch_config(workflow_file_override=workflow_file)
    if not cfg:
        return False
    url = f"https://api.github.com/repos/{cfg['repo']}/actions/workflows/{cfg['workflow_file']}/dispatches"
    body = json.dumps({"ref": cfg["branch"], "inputs": inputs}).encode("utf-8")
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
        print(f"[ghaTrigger] GitHub dispatch ({workflow_file}) returned HTTP {exc.code}")
        return False
    except Exception as exc:
        print(f"[ghaTrigger] GitHub dispatch ({workflow_file}) failed: {exc}")
        return False


def trigger_gha_collector(max_enqueue: int = 100, timeout_s: float = 15.0) -> bool:
    """Dispatch Worker 1 (Last Added Collector) workflow."""
    wf = (os.environ.get("GITHUB_WORKFLOW_FILE") or "setcast-collector.yml").strip()
    return _dispatch_workflow(
        wf,
        {"max_enqueue": str(max(1, min(100, int(max_enqueue))))},
        timeout_s=timeout_s,
    )


def trigger_gha_enricher(max_enrich: int = 10, max_tracked: int = 3, timeout_s: float = 15.0) -> bool:
    """Dispatch Worker 2 (Enricher + Tracked follow-ups) workflow."""
    wf = (os.environ.get("GITHUB_ENRICHER_WORKFLOW_FILE") or "setcast-enricher.yml").strip()
    return _dispatch_workflow(
        wf,
        {
            "max_enrich": str(max(1, min(20, int(max_enrich)))),
            "max_tracked": str(max(0, min(10, int(max_tracked)))),
        },
        timeout_s=timeout_s,
    )
