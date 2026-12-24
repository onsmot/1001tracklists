"""yt-dlp executable lookup, cookie inspection, and ordered download strategies."""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("audioPipeline")

YOUTUBE_AUTH_COOKIE_NAMES = {
    "LOGIN_INFO",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "SID",
    "HSID",
    "SSID",
    "__Secure-1PSID",
    "__Secure-3PSID",
}


def build_download_strategies(
    platform_kind: str,
    yt_ck: str | None = None,
    mc_ck: str | None = None,
    eff_proxy: str = "",
) -> list[dict[str, Any]]:
    """Build ordered ``yt-dlp`` strategies with no-cookies attempts strictly first.

    Args:
        platform_kind: Platform slug (``youtube``, ``mixcloud``, ``bbc``, etc.).
        yt_ck: Optional path to a YouTube Netscape ``cookies.txt`` file.
        mc_ck: Optional path to a Mixcloud Netscape ``cookies.txt`` file.
        eff_proxy: Effective HTTP(S) proxy URL or empty string.

    Returns:
        Ordered list of strategy dicts with keys ``label``, ``cookies``,
        ``clients``, and ``use_proxy``.
    """
    if platform_kind == "youtube":
        strategies: list[dict[str, Any]] = [
            {
                "label": "mweb,web_safari,web,tv(no-cookies)",
                "cookies": None,
                "clients": "mweb,web_safari,web,tv",
                "use_proxy": False,
            },
            {
                "label": "android_vr,tv_simply,web_embedded,mweb(no-cookies)",
                "cookies": None,
                "clients": "android_vr,tv_simply,web_embedded,mweb",
                "use_proxy": False,
            },
        ]
        if eff_proxy:
            strategies.extend(
                [
                    {
                        "label": "proxy+mweb,web_safari,web,tv(no-cookies)",
                        "cookies": None,
                        "clients": "mweb,web_safari,web,tv",
                        "use_proxy": True,
                    },
                    {
                        "label": "proxy+android_vr,tv_simply(no-cookies)",
                        "cookies": None,
                        "clients": "android_vr,tv_simply",
                        "use_proxy": True,
                    },
                ]
            )
        if yt_ck:
            strategies.append(
                {
                    "label": "cookies+mweb,web_safari,web,tv",
                    "cookies": yt_ck,
                    "clients": "mweb,web_safari,web,tv",
                    "use_proxy": False,
                }
            )
            if eff_proxy:
                strategies.append(
                    {
                        "label": "proxy+cookies+mweb,web_safari,web,tv",
                        "cookies": yt_ck,
                        "clients": "mweb,web_safari,web,tv",
                        "use_proxy": True,
                    }
                )
        return strategies

    if platform_kind == "mixcloud":
        strategies = [
            {
                "label": "mixcloud(no-cookies)",
                "cookies": None,
                "clients": None,
                "use_proxy": False,
            }
        ]
        if eff_proxy:
            strategies.append(
                {
                    "label": "proxy+mixcloud(no-cookies)",
                    "cookies": None,
                    "clients": None,
                    "use_proxy": True,
                }
            )
        if mc_ck:
            strategies.append(
                {
                    "label": "mixcloud+cookies",
                    "cookies": mc_ck,
                    "clients": None,
                    "use_proxy": False,
                }
            )
            if eff_proxy:
                strategies.append(
                    {
                        "label": "proxy+mixcloud+cookies",
                        "cookies": mc_ck,
                        "clients": None,
                        "use_proxy": True,
                    }
                )
        return strategies

    if platform_kind == "bbc":
        strategies = [
            {
                "label": "bbc",
                "cookies": None,
                "clients": None,
                "use_proxy": False,
            }
        ]
        if eff_proxy:
            strategies.append(
                {
                    "label": "proxy+bbc",
                    "cookies": None,
                    "clients": None,
                    "use_proxy": True,
                }
            )
        return strategies

    return [
        {"label": platform_kind, "cookies": None, "clients": None, "use_proxy": False}
    ]


def inspect_youtube_cookies_file(file_path: str | Path) -> dict[str, Any]:
    """Inspect a Netscape ``cookies.txt`` file for authenticated YouTube rows.

    Args:
        file_path: Path to the exported Netscape cookie jar.

    Returns:
        Dict with ``total_rows``, ``youtube_rows``, and ``has_auth_cookies``.
    """
    total_rows = 0
    youtube_rows = 0
    has_auth = False
    try:
        raw = Path(file_path).read_text(encoding="utf-8", errors="replace")
        for line in raw.splitlines():
            trimmed = line.strip()
            if not trimmed:
                continue
            if trimmed.startswith("#HttpOnly_"):
                clean = trimmed[len("#HttpOnly_") :]
            elif trimmed.startswith("#"):
                continue
            else:
                clean = trimmed
            cols = clean.split("\t")
            if len(cols) < 6:
                continue
            total_rows += 1
            domain = cols[0].lower()
            name = cols[5].strip()
            if "youtube.com" in domain or "google.com" in domain:
                youtube_rows += 1
                if name in YOUTUBE_AUTH_COOKIE_NAMES:
                    has_auth = True
    except OSError as exc:
        logger.debug("Could not inspect YouTube cookies file %s: %s", file_path, exc)
    return {
        "total_rows": total_rows,
        "youtube_rows": youtube_rows,
        "has_auth_cookies": has_auth,
    }


def find_yt_dlp_cmd(root_dir: Path | None = None) -> list[str]:
    """Locate the ``yt-dlp`` executable (local ``bin/``, ``PATH``, or Python module).

    Args:
        root_dir: Optional repository root directory to check for ``bin/yt-dlp``.

    Returns:
        Command prefix list suitable for :func:`subprocess.Popen`.
    """
    base = root_dir or Path.cwd()
    local_bin = base / "bin" / "yt-dlp"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    which_bin = shutil.which("yt-dlp")
    if which_bin:
        return [which_bin]
    return [sys.executable, "-m", "yt_dlp"]
