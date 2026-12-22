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


def _dispatch_workflow(
    workflow_file: str,
    inputs: dict[str, Any] | None = None,
    timeout_s: float = 15.0,
) -> bool:
    cfg = get_gha_dispatch_config(workflow_file_override=workflow_file)
    if not cfg:
        return False
    url = f"https://api.github.com/repos/{cfg['repo']}/actions/workflows/{cfg['workflow_file']}/dispatches"
    payload: dict[str, Any] = {"ref": cfg["branch"]}
    if inputs:
        payload["inputs"] = inputs
    body = json.dumps(payload).encode("utf-8")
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


def trigger_gha_collector(max_enqueue: int | None = None, timeout_s: float = 15.0) -> bool:
    """Dispatch Worker 1 (Last Added Collector) workflow.

    When *max_enqueue* is omitted, the workflow reads live settings from VPS ``/api/internal/config``.
    """
    wf = (os.environ.get("GITHUB_WORKFLOW_FILE") or "setcast-collector.yml").strip()
    inputs: dict[str, str] = {}
    if max_enqueue is not None:
        inputs["max_enqueue"] = str(max(1, min(100, int(max_enqueue))))
    return _dispatch_workflow(wf, inputs=inputs or None, timeout_s=timeout_s)


def trigger_gha_enricher(
    max_enrich: int | None = None,
    max_tracked: int | None = None,
    timeout_s: float = 15.0,
) -> bool:
    """Dispatch Worker 2 (Enricher + Tracked follow-ups) workflow.

    When overrides are omitted, the workflow reads live settings from VPS ``/api/internal/config``.
    """
    wf = (os.environ.get("GITHUB_ENRICHER_WORKFLOW_FILE") or "setcast-enricher.yml").strip()
    inputs: dict[str, str] = {}
    if max_enrich is not None:
        inputs["max_enrich"] = str(max(1, min(20, int(max_enrich))))
    if max_tracked is not None:
        inputs["max_tracked"] = str(max(0, min(10, int(max_tracked))))
    return _dispatch_workflow(wf, inputs=inputs or None, timeout_s=timeout_s)
