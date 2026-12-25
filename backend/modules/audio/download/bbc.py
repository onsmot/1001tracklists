"""BBC Sounds / Programmes playlist resolution and fallback stream downloader."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from collections.abc import Callable

from .ffmpeg_tools import run_cmd
from .hearthis import download_direct_audio_stream
from .security import BROWSER_USER_AGENT, is_safe_http_url

BBC_MEDIASETS = (
    "audio-nondrm-download",
    "audio-syndication",
    "pc",
    "mobile-tablet-main",
)


def normalize_bbc_url(raw_url: str) -> tuple[str, str | None]:
    """Normalize a BBC Sounds / iPlayer / Programmes link to its canonical URL.

    Args:
        raw_url: BBC programme URL in any supported path format.

    Returns:
        Tuple ``(canonical_url, pid)`` where *pid* is the 8-character identifier
        or ``None`` when the URL does not match a programme pattern.
    """
    match = re.search(
        r"bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})(?:[/?#]|$)",
        raw_url or "",
        re.I,
    )
    if not match:
        return raw_url, None
    pid = match.group(1).lower()
    return f"https://www.bbc.co.uk/programmes/{pid}", pid


def bbc_fetch_json(
    url: str, proxy_url: str = "", timeout_s: float = 20.0
) -> dict[str, Any]:
    """Fetch a JSON object from BBC API endpoints with optional proxy routing."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": "https://www.bbc.co.uk/",
            "Accept": "application/json",
        },
    )
    opener = (
        urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
        if proxy_url
        else urllib.request.build_opener()
    )
    with opener.open(req, timeout=timeout_s) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"HTTP {resp.status} при запросе BBC API")
        text = resp.read().decode("utf-8", errors="replace")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise RuntimeError("Некорректный JSON-ответ BBC API")
    return data


def resolve_bbc_audio_stream(pid: str, proxy_url: str = "") -> dict[str, Any]:
    """Resolve the highest-priority audio stream for a BBC programme *pid*.

    Tries ``playlist.json`` to obtain the version PID (``vpid``) and queries
    :data:`BBC_MEDIASETS` via ``open.live.bbc.co.uk/mediaselector``.

    Args:
        pid: 8-character BBC programme identifier.
        proxy_url: Optional HTTP(S) UK proxy URL.

    Returns:
        Dictionary containing ``url``, ``kind`` (``direct``/``hls``/``dash``),
        ``ext``, ``bitrate``, ``mediaset``, and ``vpid``.

    Raises:
        ValueError: If *pid* is malformed.
        RuntimeError: If no accessible stream is found or geo-restricted.
    """
    clean_pid = (pid or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]{8}", clean_pid):
        raise ValueError(f"Некорректный BBC PID: {pid}")

    playlist_url = f"https://www.bbc.co.uk/programmes/{clean_pid}/playlist.json"
    playlist = bbc_fetch_json(playlist_url, proxy_url=proxy_url)

    vpid = ""
    default_ver = playlist.get("defaultAvailableVersion")
    if isinstance(default_ver, dict) and isinstance(default_ver.get("pid"), str):
        vpid = default_ver["pid"].strip()
    if not vpid:
        for key in ("allAvailableVersions", "versions"):
            versions = playlist.get(key)
            if isinstance(versions, list):
                for item in versions:
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("pid"), str)
                        and item["pid"].strip()
                    ):
                        vpid = item["pid"].strip()
                        break
            if vpid:
                break
    if not vpid:
        raise RuntimeError("BBC playlist.json не содержит доступного vpid для аудио.")

    candidates: list[dict[str, Any]] = []
    saw_geo_error = False
    last_ms_err = ""

    for mediaset in BBC_MEDIASETS:
        ms_url = (
            f"https://open.live.bbc.co.uk/mediaselector/6/select/version/2.0/"
            f"mediaset/{mediaset}/vpid/{urllib.parse.quote(vpid)}/format/json"
        )
        try:
            data = bbc_fetch_json(ms_url, proxy_url=proxy_url)
        except urllib.error.HTTPError as http_exc:
            last_ms_err = f"HTTP {http_exc.code}"
            if http_exc.code == 403:
                saw_geo_error = True
            continue
        except Exception as exc:
            last_ms_err = str(exc)
            continue

        result_state = str(data.get("result") or "").lower()
        if result_state == "geolocation":
            saw_geo_error = True
            continue

        media_list = data.get("media")
        if not isinstance(media_list, list):
            continue

        for entry in media_list:
            if not isinstance(entry, dict):
                continue
            kind_raw = str(entry.get("kind") or "").lower()
            mime_raw = str(entry.get("type") or "").lower()
            if kind_raw and kind_raw != "audio" and not mime_raw.startswith("audio"):
                continue
            bitrate_raw = entry.get("bitrate")
            try:
                bitrate = int(float(bitrate_raw)) if bitrate_raw is not None else 0
            except (TypeError, ValueError):
                bitrate = 0
            conns = entry.get("connection")
            if not isinstance(conns, list):
                continue
            for conn in conns:
                if not isinstance(conn, dict):
                    continue
                href = is_safe_http_url(str(conn.get("href") or ""))
                if not href:
                    continue
                tf = str(conn.get("transferFormat") or "").lower()
                href_lower = href.lower()
                if tf == "hls" or ".m3u8" in href_lower:
                    stream_kind = "hls"
                    kind_rank = 1
                    ext = "m4a"
                elif tf == "dash" or ".mpd" in href_lower:
                    stream_kind = "dash"
                    kind_rank = 2
                    ext = "m4a"
                else:
                    stream_kind = "direct"
                    kind_rank = 0
                    path_lower = urllib.parse.urlsplit(href).path.lower()
                    if (
                        path_lower.endswith(".m4a")
                        or "mp4" in mime_raw
                        or "aac" in mime_raw
                    ):
                        ext = "m4a"
                    elif path_lower.endswith(".ogg"):
                        ext = "ogg"
                    else:
                        ext = "mp3"
                https_rank = 0 if href_lower.startswith("https://") else 1
                candidates.append(
                    {
                        "url": href,
                        "kind": stream_kind,
                        "ext": ext,
                        "bitrate": bitrate,
                        "mediaset": mediaset,
                        "vpid": vpid,
                        "_sort": (kind_rank, https_rank, -bitrate),
                    }
                )

    if not candidates:
        if saw_geo_error:
            raise RuntimeError(
                "BBC geolocation restriction: доступ закрыт для текущего IP (нужен UK-прокси в TRACKLISTS_PROXY_URL)."
            )
        detail = f" ({last_ms_err})" if last_ms_err else ""
        raise RuntimeError(f"BBC mediaselector не вернул аудиопотоков{detail}.")

    candidates.sort(key=lambda c: c["_sort"])
    best = dict(candidates[0])
    best.pop("_sort", None)
    return best


def download_bbc_stream_fallback(
    resolved: dict[str, Any],
    dest_path: Path,
    label: str,
    proxy_url: str = "",
    timeout_s: int = 300,
    on_stage: Callable[[str, str], None] | None = None,
) -> None:
    """Download a resolved BBC stream via direct HTTP or ``ffmpeg`` copy.

    Args:
        resolved: Stream dictionary returned by :func:`resolve_bbc_audio_stream`.
        dest_path: Destination local audio path.
        label: Platform display name for progress callbacks.
        proxy_url: Optional HTTP(S) proxy URL.
        timeout_s: Download timeout in seconds.
        on_stage: Optional progress callback ``(stage, message)``.

    Raises:
        RuntimeError: If the resulting file is missing or smaller than 64 KB.
    """
    stream_url = str(resolved["url"])
    kind = str(resolved.get("kind") or "direct")
    if kind == "direct":
        download_direct_audio_stream(
            stream_url=stream_url,
            dest_path=dest_path,
            label=label,
            timeout_s=timeout_s,
            on_stage=on_stage,
            referer="https://www.bbc.co.uk/",
            proxy_url=proxy_url,
        )
        return

    if on_stage:
        on_stage("downloading", f"Загрузка потока {label} ({kind.upper()})...")

    args = [
        "ffmpeg",
        "-y",
        "-nostats",
        "-loglevel",
        "error",
        "-user_agent",
        BROWSER_USER_AGENT,
        "-headers",
        "Referer: https://www.bbc.co.uk/\r\n",
    ]
    if proxy_url and proxy_url.lower().startswith(("http://", "https://")):
        args.extend(["-http_proxy", proxy_url])
    args.extend(["-i", stream_url, "-vn", "-c:a", "copy"])
    if kind == "hls" and dest_path.suffix.lower() in (".m4a", ".mp4"):
        args.extend(["-bsf:a", "aac_adtstoasc"])
    args.append(str(dest_path))

    run_cmd(args, timeout_s=timeout_s)
    if not dest_path.exists() or dest_path.stat().st_size < 64 * 1024:
        raise RuntimeError("Скачанный BBC-поток слишком мал или повреждён")


# Backwards-compatible private alias
_bbc_fetch_json = bbc_fetch_json
