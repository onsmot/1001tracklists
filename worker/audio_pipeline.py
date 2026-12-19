"""Audio download, yt-dlp execution, and ffmpeg transcoding pipeline."""

from __future__ import annotations

import base64
import html as html_lib
import ipaddress
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .models import MediaSource

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ALLOWED_MEDIA_HOSTS = (
    "soundcloud.com",
    "api.soundcloud.com",
    "w.soundcloud.com",
    "podcasts.apple.com",
    "embed.podcasts.apple.com",
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "hearthis.at",
    "www.hearthis.at",
    "app.hearthis.at",
    "api-v2.hearthis.at",
    "hearthis.app",
    "mixcloud.com",
    "www.mixcloud.com",
    "bbc.co.uk",
    "www.bbc.co.uk",
    "bbc.com",
    "www.bbc.com",
    "open.live.bbc.co.uk",
)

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


def _is_private_ip_or_loopback(hostname: str) -> bool:
    lower = (hostname or "").lower()
    if lower in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return True
    try:
        ip = ipaddress.ip_address(lower)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def validate_external_media_url(raw_url: str) -> str:
    parsed = urllib.parse.urlsplit(raw_url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Неподдерживаемый протокол медиаисточника")
    host = (parsed.hostname or "").lower()
    if not host or _is_private_ip_or_loopback(host):
        raise ValueError("Запрещенный локальный адрес медиаисточника")
    is_known = any(host == h or host.endswith(f".{h}") for h in ALLOWED_MEDIA_HOSTS)
    is_direct = bool(re.search(r"\.(mp3|m4a|aac|ogg|wav)(\?|$)", parsed.path, re.I))
    if not is_known and not is_direct:
        raise ValueError(f"Неизвестный медиахост: {host}")
    return urllib.parse.urlunsplit(parsed)


def sanitize_job_file_id(job_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", job_id or "")
    if not cleaned:
        raise ValueError("Некорректный идентификатор задания")
    return cleaned


def resolve_safe_download_path(download_dir: Path, filename: str) -> Path:
    download_dir.mkdir(parents=True, exist_ok=True)
    base_name = Path(filename).name
    resolved = (download_dir / base_name).resolve()
    if download_dir.resolve() not in resolved.parents:
        raise ValueError("Нарушение границ директории загрузок")
    return resolved


def _is_safe_http_url(raw: str) -> str | None:
    try:
        parsed = urllib.parse.urlsplit(raw.strip())
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if not host or _is_private_ip_or_loopback(host):
            return None
        return urllib.parse.urlunsplit(parsed)
    except Exception:
        return None


def _run_cmd(
    cmd: list[str],
    timeout_s: int = 480,
    on_stdout_line: Callable[[str], None] | None = None,
) -> None:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if on_stdout_line else subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    tail_lines: list[str] = []
    started = time.monotonic()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if time.monotonic() - started > timeout_s:
                proc.kill()
                raise TimeoutError(f"Превышено время выполнения {cmd[0]}")
            stripped = line.rstrip("\r\n")
            if stripped:
                tail_lines.append(stripped)
                if len(tail_lines) > 30:
                    tail_lines.pop(0)
                if on_stdout_line:
                    on_stdout_line(stripped)
        ret = proc.wait(timeout=max(5, int(timeout_s - (time.monotonic() - started))))
        if ret != 0:
            err_tail = ""
            if proc.stderr is not None:
                err_tail = proc.stderr.read()[-400:]
            if not err_tail:
                err_tail = "\n".join(tail_lines[-8:])[-400:]
            raise RuntimeError(f"{cmd[0]} завершился с кодом {ret}: {err_tail}")
    finally:
        if proc.poll() is None:
            proc.kill()


def probe_duration_seconds(file_path: Path) -> int:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        val = float(res.stdout.strip())
        return max(1, round(val)) if math.isfinite(val) and val > 0 else 3600
    except Exception:
        return 3600


def load_artwork_bytes(artwork_input: str) -> bytes:
    trimmed = (artwork_input or "").strip()
    if not trimmed:
        raise ValueError("Пустой адрес обложки")
    m = re.match(r"^data:image/(?:jpeg|jpg|png|webp|gif);base64,([A-Za-z0-9+/=]+)$", trimmed, re.I)
    if m:
        raw = base64.b64decode(m.group(1))
        if len(raw) < 32 or len(raw) > 8 * 1024 * 1024:
            raise ValueError("Размер загруженного изображения должен быть до 8 МБ.")
        return raw

    safe_url = _is_safe_http_url(trimmed)
    if not safe_url:
        raise ValueError("Некорректная или запрещённая ссылка на обложку")
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20.0) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"Не удалось загрузить обложку (HTTP {resp.status})")
        buf = resp.read()
    if len(buf) < 32 or len(buf) > 15 * 1024 * 1024:
        raise ValueError("Изображение слишком маленькое или превышает 15 МБ.")
    return buf


def prepare_artwork_files(
    artwork_url: str, safe_id: str, download_dir: Path
) -> tuple[str | None, str | None]:
    if not artwork_url:
        return None, None
    raw_path = resolve_safe_download_path(download_dir, f"{safe_id}_raw_art")
    cover_hq_path = resolve_safe_download_path(download_dir, f"{safe_id}_cover.jpg")
    thumb_path = resolve_safe_download_path(download_dir, f"{safe_id}_thumb.jpg")
    try:
        buf = load_artwork_bytes(artwork_url)
        raw_path.write_bytes(buf)
        _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(raw_path),
                "-vf",
                "scale=1000:1000:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-q:v",
                "2",
                str(cover_hq_path),
            ],
            timeout_s=60,
        )
        _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(raw_path),
                "-vf",
                "scale=320:320:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-q:v",
                "5",
                str(thumb_path),
            ],
            timeout_s=60,
        )
        return (
            str(cover_hq_path) if cover_hq_path.exists() else None,
            str(thumb_path) if thumb_path.exists() else None,
        )
    except Exception:
        return None, None
    finally:
        if raw_path.exists():
            try:
                raw_path.unlink()
            except Exception:
                pass


def _extract_hearthis_attrs(html: str) -> tuple[str | None, str | None, str | None]:
    src_m = re.search(r'data-src="([^"]+)"', html, re.I)
    det_m = re.search(r'data-detail="([^"]+)"', html, re.I)
    id_m = re.search(r'data-(?:trackid|id)="(\d+)"', html, re.I)
    stream_url = None
    if src_m:
        decoded = html_lib.unescape(src_m.group(1)).strip()
        if "preview.hearthis.at" not in decoded:
            stream_url = _is_safe_http_url(decoded)
    detail_path = html_lib.unescape(det_m.group(1)).strip() if det_m else None
    track_id = id_m.group(1) if id_m else None
    return stream_url, detail_path, track_id


def _fetch_hearthis_embed(embed_url: str) -> tuple[str | None, str | None]:
    safe_url = _is_safe_http_url(embed_url)
    if not safe_url:
        return None, None
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": "https://hearthis.at/",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            if resp.status < 200 or resp.status >= 300:
                return None, None
            html = resp.read().decode("utf-8", errors="replace")
        stream_url, detail_path, _ = _extract_hearthis_attrs(html)
        return stream_url, detail_path
    except Exception:
        return None, None


def _fetch_hearthis_api(artist_slug_path: str) -> tuple[list[str], str | None, str | None]:
    clean = artist_slug_path.strip("/")
    if not clean or len(clean.split("/")) < 2:
        return [], None, None
    api_url = f"https://api-v2.hearthis.at/{clean}/"
    req = urllib.request.Request(
        api_url,
        headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            if resp.status < 200 or resp.status >= 300:
                return [], None, None
            text = resp.read().decode("utf-8", errors="replace")
        if not text or text.lstrip().startswith("<"):
            return [], None, None
        data = json.loads(text)
    except Exception:
        return [], None, None

    stream_urls: list[str] = []

    def push(val: object) -> None:
        if not isinstance(val, str) or not val.strip():
            return
        safe = _is_safe_http_url(val.strip())
        if safe and "preview.hearthis.at" not in safe and safe not in stream_urls:
            stream_urls.append(safe)

    if data.get("downloadable") in ("1", 1, True):
        push(data.get("download_url"))
    push(data.get("stream_url"))
    push(data.get("download_url"))
    permalink = (
        _is_safe_http_url(data["permalink_url"])
        if isinstance(data.get("permalink_url"), str)
        else None
    )
    track_id = str(data["id"]) if data.get("id") is not None else None
    return stream_urls, permalink, track_id


def resolve_hearthis_audio_candidates(raw_url: str) -> tuple[list[str], str | None]:
    stream_urls: list[str] = []
    canonical_page_url: str | None = None
    detail_path: str | None = None

    def push_unique(u: str | None) -> None:
        if not u:
            return
        safe = _is_safe_http_url(u)
        if safe and "preview.hearthis.at" not in safe and safe not in stream_urls:
            stream_urls.append(safe)

    embed_m = re.search(r"hearthis\.at/embed/(\d+)", raw_url, re.I)
    if embed_m:
        embed_id = embed_m.group(1)
        s_url, d_path = _fetch_hearthis_embed(
            f"https://app.hearthis.at/embed/{embed_id}/transparent_black/"
        )
        push_unique(s_url)
        if d_path:
            detail_path = d_path
        if not s_url and "app.hearthis.at/embed/" not in raw_url:
            alt_s, alt_d = _fetch_hearthis_embed(raw_url)
            push_unique(alt_s)
            if not detail_path and alt_d:
                detail_path = alt_d
    else:
        parsed = urllib.parse.urlsplit(raw_url)
        segs = [s for s in parsed.path.split("/") if s]
        reserved = {"embed", "categories", "feed", "search", "set", "sets", "_"}
        if len(segs) >= 2 and segs[0].lower() not in reserved:
            detail_path = f"/{segs[0]}/{segs[1]}/"

    if detail_path:
        norm = detail_path if detail_path.startswith("/") else f"/{detail_path}"
        canonical_page_url = f"https://hearthis.at{norm if norm.endswith('/') else norm + '/'}"
        api_streams, permalink, track_id = _fetch_hearthis_api(norm)
        for u in api_streams:
            push_unique(u)
        if permalink:
            canonical_page_url = permalink
        if not stream_urls and track_id:
            s_url, _ = _fetch_hearthis_embed(
                f"https://app.hearthis.at/embed/{track_id}/transparent_black/"
            )
            push_unique(s_url)

    if not stream_urls and not embed_m:
        try:
            req = urllib.request.Request(raw_url, headers={"User-Agent": BROWSER_USER_AGENT})
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                if 200 <= resp.status < 300:
                    html = resp.read().decode("utf-8", errors="replace")
                    s_url, _d, t_id = _extract_hearthis_attrs(html)
                    push_unique(s_url)
                    if not stream_urls and t_id:
                        fb_s, _ = _fetch_hearthis_embed(
                            f"https://app.hearthis.at/embed/{t_id}/transparent_black/"
                        )
                        push_unique(fb_s)
        except Exception:
            pass

    return stream_urls, canonical_page_url


def download_direct_audio_stream(
    stream_url: str,
    dest_path: Path,
    label: str,
    timeout_s: int,
    on_stage: Callable[[str, str], None] | None = None,
    referer: str = "https://hearthis.at/",
    proxy_url: str = "",
) -> None:
    safe_url = _is_safe_http_url(stream_url)
    if not safe_url:
        raise ValueError("Недопустимый URL аудиопотока")

    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": referer,
            "Accept": "audio/*,*/*;q=0.8",
        },
    )
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        if proxy_url
        else urllib.request.build_opener()
    )
    with opener.open(req, timeout=timeout_s) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"HTTP {resp.status} при скачивании аудиопотока")
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/html" in ctype or "application/json" in ctype:
            raise RuntimeError(f"Сервер вернул {ctype} вместо аудиофайла")
        total_raw = resp.headers.get("content-length") or ""
        total_bytes = int(total_raw) if total_raw.isdigit() else 0

        received = 0
        checked_head = False
        last_report = 0.0
        with dest_path.open("wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                if not checked_head:
                    checked_head = True
                    head_txt = chunk[:64].decode("utf-8", errors="ignore").lstrip().lower()
                    if head_txt.startswith("<!doctype") or head_txt.startswith("<html"):
                        raise RuntimeError("Вместо аудиопотока получена HTML-страница")
                fh.write(chunk)
                received += len(chunk)
                now = time.monotonic()
                if on_stage and now - last_report > 0.7:
                    last_report = now
                    mb = received / (1024 * 1024)
                    if total_bytes > 0:
                        pct = min(99, round((received / total_bytes) * 100))
                        total_mb = total_bytes / (1024 * 1024)
                        on_stage("downloading", f"Загрузка с {label}: {pct}% ({mb:.1f} / {total_mb:.1f} МБ)")
                    else:
                        on_stage("downloading", f"Загрузка с {label}: {mb:.1f} МБ")

    if not dest_path.exists() or dest_path.stat().st_size < 64 * 1024:
        raise RuntimeError("Скачанный аудиофайл слишком мал или повреждён")


BBC_MEDIASETS = (
    "audio-nondrm-download",
    "audio-syndication",
    "pc",
    "mobile-tablet-main",
)


def normalize_bbc_url(raw_url: str) -> tuple[str, str | None]:
    match = re.search(
        r"bbc\.(?:co\.uk|com)/(?:programmes|sounds/play|iplayer/episode)/([a-z0-9]{8})(?:[/?#]|$)",
        raw_url or "",
        re.I,
    )
    if not match:
        return raw_url, None
    pid = match.group(1).lower()
    return f"https://www.bbc.co.uk/programmes/{pid}", pid


def _bbc_fetch_json(url: str, proxy_url: str = "", timeout_s: float = 20.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Referer": "https://www.bbc.co.uk/",
            "Accept": "application/json",
        },
    )
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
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
    clean_pid = (pid or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]{8}", clean_pid):
        raise ValueError(f"Некорректный BBC PID: {pid}")

    playlist_url = f"https://www.bbc.co.uk/programmes/{clean_pid}/playlist.json"
    playlist = _bbc_fetch_json(playlist_url, proxy_url=proxy_url)

    vpid = ""
    default_ver = playlist.get("defaultAvailableVersion")
    if isinstance(default_ver, dict) and isinstance(default_ver.get("pid"), str):
        vpid = default_ver["pid"].strip()
    if not vpid:
        for key in ("allAvailableVersions", "versions"):
            versions = playlist.get(key)
            if isinstance(versions, list):
                for item in versions:
                    if isinstance(item, dict) and isinstance(item.get("pid"), str) and item["pid"].strip():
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
            data = _bbc_fetch_json(ms_url, proxy_url=proxy_url)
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
                href = _is_safe_http_url(str(conn.get("href") or ""))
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
                    if path_lower.endswith(".m4a") or "mp4" in mime_raw or "aac" in mime_raw:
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

    _run_cmd(args, timeout_s=timeout_s)
    if not dest_path.exists() or dest_path.stat().st_size < 64 * 1024:
        raise RuntimeError("Скачанный BBC-поток слишком мал или повреждён")


def build_download_strategies(
    platform_kind: str,
    yt_ck: str | None = None,
    mc_ck: str | None = None,
    eff_proxy: str = "",
) -> list[dict[str, Any]]:
    """Build ordered yt-dlp strategies with no-cookies attempts strictly first."""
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

    return [{"label": platform_kind, "cookies": None, "clients": None, "use_proxy": False}]



def inspect_youtube_cookies_file(file_path: str | Path) -> dict[str, Any]:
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
    except Exception:
        pass
    return {"total_rows": total_rows, "youtube_rows": youtube_rows, "has_auth_cookies": has_auth}


def find_yt_dlp_cmd(root_dir: Path | None = None) -> list[str]:
    base = root_dir or Path.cwd()
    local_bin = base / "bin" / "yt-dlp"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    which_bin = shutil.which("yt-dlp")
    if which_bin:
        return [which_bin]
    return [sys.executable, "-m", "yt_dlp"]


def select_bitrate_kbps(duration_seconds: int, allow_large_mtproto: bool) -> int:
    target_max_bytes = 1950 * 1024 * 1024 if allow_large_mtproto else 47 * 1024 * 1024
    dur = max(1, duration_seconds)
    max_safe_kbps = math.floor((target_max_bytes * 8) / (dur * 1000))
    ladder = (
        [320, 256, 192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32, 24]
        if allow_large_mtproto
        else [192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32, 24]
    )
    return next((b for b in ladder if b <= max_safe_kbps), 24)


@dataclass
class PreparedAudioResult:
    audio_paths: list[str]
    cover_hq_path: str | None
    thumb_path: str | None
    duration_seconds: int
    bitrate_kbps: int
    total_size_bytes: int
    source_platform: str


def download_and_prepare_audio(
    *,
    job_id: str,
    media_sources: list[MediaSource],
    audio_format: str,
    title: str,
    performer: str,
    album: str,
    genre: str,
    date: str,
    artwork_url: str,
    allow_large_mtproto: bool = False,
    youtube_cookies_path: str | None = None,
    mixcloud_cookies_path: str | None = None,
    proxy_url: str = "",
    data_dir: Path | None = None,
    on_stage: Callable[[str, str], None] | None = None,
) -> PreparedAudioResult:
    root_dir = Path.cwd()
    dl_dir = (data_dir or root_dir / "data") / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    safe_id = sanitize_job_file_id(job_id)

    yt_dlp_base = find_yt_dlp_cmd(root_dir)
    plugins_dir = root_dir / "bin" / "ytdlp-plugins"
    has_plugins_dir = plugins_dir.exists()

    ordered = [s for s in media_sources if s.downloadable] + [s for s in media_sources if not s.downloadable]
    if not ordered:
        raise RuntimeError(
            "На странице этого треклиста не найдены ссылки на аудиопоток (SoundCloud / BBC Sounds / YouTube / Mixcloud / HearThis)."
        )

    downloaded_raw: Path | None = None
    used_platform = ordered[0].platform
    last_err = ""

    for source in ordered:
        for attempt in (1, 2):
            try:
                safe_media_url = validate_external_media_url(source.url)
                if on_stage:
                    on_stage(
                        "downloading",
                        f"Подключение к {source.label}{' (повтор)' if attempt > 1 else ''}...",
                    )
                out_template = str(resolve_safe_download_path(dl_dir, f"{safe_id}_src.%(ext)s"))
                is_hearthis = (
                    source.platform == "hearthis"
                    or "hearthis.at" in safe_media_url
                    or "hearthis.app" in safe_media_url
                )
                yt_target = safe_media_url

                if is_hearthis:
                    print(f"[audioPipeline] Trying direct HearThis.at stream resolution for {safe_media_url}")
                    candidates_ht, canon_ht = resolve_hearthis_audio_candidates(safe_media_url)
                    if canon_ht:
                        yt_target = canon_ht
                    for stream_url in candidates_ht:
                        direct_path = resolve_safe_download_path(dl_dir, f"{safe_id}_src.mp3")
                        try:
                            download_direct_audio_stream(
                                stream_url=stream_url,
                                dest_path=direct_path,
                                label=source.label,
                                timeout_s=900 if allow_large_mtproto else 300,
                                on_stage=on_stage,
                            )
                            downloaded_raw = direct_path
                            used_platform = "hearthis"
                            print(f"[audioPipeline] Downloaded HearThis.at direct stream cleanly ({stream_url})")
                            break
                        except Exception as direct_exc:
                            last_err = str(direct_exc)
                            print(f"[audioPipeline] HearThis.at direct stream failed ({stream_url}): {last_err}")
                            if direct_path.exists():
                                direct_path.unlink(missing_ok=True)
                    if downloaded_raw:
                        break
                    print(f"[audioPipeline] Falling back to yt-dlp for HearThis.at target: {yt_target}")

                is_youtube = (
                    source.platform == "youtube"
                    or "youtube.com" in yt_target
                    or "youtu.be" in yt_target
                )
                is_mixcloud = source.platform == "mixcloud" or "mixcloud.com" in yt_target
                is_bbc = (
                    source.platform == "bbc"
                    or "bbc.co.uk" in yt_target
                    or "bbc.com" in yt_target
                )
                bbc_pid: str | None = None
                if is_bbc:
                    yt_target, bbc_pid = normalize_bbc_url(yt_target)

                yt_ck = youtube_cookies_path if is_youtube else None
                mc_ck = mixcloud_cookies_path if is_mixcloud else None
                cookie_info = inspect_youtube_cookies_file(yt_ck) if yt_ck else None
                eff_proxy = proxy_url if (is_youtube or is_mixcloud or is_bbc) else ""

                if is_youtube:
                    ck_msg = (
                        f"optional fallback ({cookie_info['total_rows']} rows, ytRows={cookie_info['youtube_rows']}, auth={cookie_info['has_auth_cookies']})"
                        if cookie_info
                        else "none (no-cookies mode)"
                    )
                    print(
                        f"[audioPipeline] YouTube download target={yt_target} cookies={ck_msg} proxy={'configured' if eff_proxy else 'none'}"
                    )
                elif is_mixcloud:
                    print(
                        f"[audioPipeline] Mixcloud download target={yt_target} cookies={'optional fallback' if mc_ck else 'none (no-cookies mode)'} proxy={'configured' if eff_proxy else 'none'}"
                    )
                elif is_bbc:
                    print(
                        f"[audioPipeline] BBC Sounds download target={yt_target} pid={bbc_pid or 'unknown'} proxy={'configured' if eff_proxy else 'none'}"
                    )
                else:
                    print(f"[audioPipeline] Running yt-dlp for {source.platform} ({yt_target})")

                platform_kind = (
                    "youtube"
                    if is_youtube
                    else "mixcloud"
                    if is_mixcloud
                    else "bbc"
                    if is_bbc
                    else source.platform
                )
                strategies = build_download_strategies(
                    platform_kind=platform_kind,
                    yt_ck=yt_ck,
                    mc_ck=mc_ck,
                    eff_proxy=eff_proxy,
                )

                for s_idx, strat in enumerate(strategies):
                    isolated_ck: Path | None = None
                    if strat["cookies"] and Path(strat["cookies"]).exists():
                        tag = "mc" if is_mixcloud else "yt"
                        isolated_ck = resolve_safe_download_path(dl_dir, f"{safe_id}_{tag}_cookies_{s_idx}.txt")
                        shutil.copyfile(strat["cookies"], isolated_ck)
                    try:
                        if s_idx > 0:
                            print(f"[audioPipeline] Retrying {source.platform} with strategy: {strat['label']}")
                            if on_stage:
                                on_stage("downloading", f"Повтор {source.label} ({strat['label']})...")

                        args = [*yt_dlp_base, "--no-playlist", "--newline", "--js-runtimes", "node"]
                        if has_plugins_dir:
                            args.extend(["--plugin-dirs", str(plugins_dir)])
                        if is_youtube:
                            args.extend(["--remote-components", "ejs:github"])
                            bgutil_base = (os.environ.get("BGUTIL_BASE_URL") or "").strip().rstrip("/")
                            if bgutil_base and bgutil_base.lower().startswith(("http://", "https://")):
                                args.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_base}"])
                        if is_mixcloud:
                            args.extend(
                                [
                                    "--user-agent",
                                    BROWSER_USER_AGENT,
                                    "--add-header",
                                    "Referer:https://www.mixcloud.com/",
                                ]
                            )
                        elif is_bbc:
                            args.extend(
                                [
                                    "--user-agent",
                                    BROWSER_USER_AGENT,
                                    "--add-header",
                                    "Referer:https://www.bbc.co.uk/",
                                ]
                            )
                        if strat["clients"]:
                            args.extend(["--extractor-args", f"youtube:player_client={strat['clients']}"])
                        if strat["use_proxy"] and eff_proxy:
                            args.extend(["--proxy", eff_proxy])
                        args.extend(
                            [
                                "--concurrent-fragments",
                                "12",
                                "--socket-timeout",
                                "15",
                                "--retries",
                                "3",
                                "--fragment-retries",
                                "5",
                            ]
                        )
                        if isolated_ck:
                            args.extend(["--cookies", str(isolated_ck)])
                        args.extend(
                            [
                                "-f",
                                "bestaudio/best" if allow_large_mtproto else "bestaudio[abr<=128]/bestaudio/best",
                                "-o",
                                out_template,
                                yt_target,
                            ]
                        )

                        last_pct_report = [0.0]

                        def _on_dl_line(line: str) -> None:
                            m = re.search(
                                r"\[download\]\s+(\d+(?:\.\d+)?%)\s+of\s+~?\s*([^\s]+)(?:\s+at\s+([^\s]+))?",
                                line,
                                re.I,
                            )
                            if m and on_stage:
                                now = time.monotonic()
                                if now - last_pct_report[0] > 0.7:
                                    last_pct_report[0] = now
                                    speed = f" · {m.group(3)}" if m.group(3) else ""
                                    on_stage("downloading", f"Загрузка с {source.label}: {m.group(1)} ({m.group(2)}{speed})")

                        _run_cmd(
                            args,
                            timeout_s=900 if allow_large_mtproto else 300,
                            on_stdout_line=_on_dl_line,
                        )
                        found = [
                            p
                            for p in dl_dir.iterdir()
                            if p.name.startswith(f"{safe_id}_src.")
                            and not p.name.endswith(".part")
                            and not p.name.endswith(".ytdl")
                        ]
                        if found:
                            downloaded_raw = found[0]
                            used_platform = source.platform
                            break
                    except Exception as strat_exc:
                        last_err = str(strat_exc)
                        lower = last_err.lower()
                        retryable = (
                            "sign in to confirm" in lower
                            or "http error 403" in lower
                            or "login_required" in lower
                            or "geo-restricted" in lower
                            or "geolocation" in lower
                            or "not available in your location" in lower
                            or "country" in lower
                            or "requested format is not available" in lower
                            or "bot" in lower
                            or "po token" in lower
                            or "nsig" in lower
                            or "signature extraction" in lower
                            or "429" in lower
                            or "too many requests" in lower
                        )
                        if not retryable and s_idx + 1 >= len(strategies):
                            raise
                        if not retryable:
                            print(f"[audioPipeline] Strategy {strat['label']} failed, trying next: {last_err[:180]}")
                    finally:
                        if isolated_ck and isolated_ck.exists():
                            isolated_ck.unlink(missing_ok=True)

                if not downloaded_raw and is_bbc and bbc_pid:
                    proxy_attempts = [""] + ([eff_proxy] if eff_proxy else [])
                    for fb_proxy in proxy_attempts:
                        fb_tag = "proxy+bbc-api" if fb_proxy else "bbc-api"
                        fb_path: Path | None = None
                        try:
                            print(f"[audioPipeline] Trying BBC mediaselector fallback ({fb_tag}) for pid={bbc_pid}")
                            if on_stage:
                                on_stage("downloading", f"Резервное подключение к {source.label} ({fb_tag})...")
                            resolved = resolve_bbc_audio_stream(bbc_pid, proxy_url=fb_proxy)
                            fb_ext = str(resolved.get("ext") or "m4a")
                            fb_path = resolve_safe_download_path(dl_dir, f"{safe_id}_src.{fb_ext}")
                            download_bbc_stream_fallback(
                                resolved=resolved,
                                dest_path=fb_path,
                                label=source.label,
                                proxy_url=fb_proxy,
                                timeout_s=900 if allow_large_mtproto else 300,
                                on_stage=on_stage,
                            )
                            downloaded_raw = fb_path
                            used_platform = "bbc"
                            print(f"[audioPipeline] Downloaded BBC stream via {fb_tag} ({resolved.get('mediaset')}, {resolved.get('kind')})")
                            break
                        except Exception as fb_exc:
                            last_err = str(fb_exc)
                            print(f"[audioPipeline] BBC fallback ({fb_tag}) failed: {last_err}")
                            if fb_path and fb_path.exists():
                                fb_path.unlink(missing_ok=True)

                if downloaded_raw:
                    break
                if last_err:
                    raise RuntimeError(last_err)
            except Exception as err:
                last_err = str(err)
                break
            finally:
                if not downloaded_raw:
                    for leftover in dl_dir.glob(f"{safe_id}_src.*"):
                        leftover.unlink(missing_ok=True)
        if downloaded_raw:
            break

    if not downloaded_raw or not downloaded_raw.exists():
        clean_err = last_err or "источник недоступен"
        lower_last = last_err.lower()
        if "Sign in to confirm" in last_err or "LOGIN_REQUIRED" in last_err:
            insp = inspect_youtube_cookies_file(youtube_cookies_path) if youtube_cookies_path else None
            if not insp:
                clean_err = (
                    "YouTube ограничил загрузку с серверного IP (нужен bgutil/прокси или опциональный cookies.txt). "
                    "Попробуйте другой источник (SoundCloud / Apple Podcasts / BBC) или задайте TRACKLISTS_PROXY_URL."
                )
            elif not insp["has_auth_cookies"]:
                clean_err = (
                    f"В загруженном cookies.txt ({insp['total_rows']} строк) отсутствуют авторизованные cookie YouTube "
                    "(LOGIN_INFO/SAPISID/SID). Экспортируйте cookies заново в окне Инкогнито через youtube.com/robots.txt."
                )
            else:
                clean_err = (
                    f"YouTube отклонил сессию с IP GitHub Actions, несмотря на cookies ({insp['total_rows']} строк)."
                )
        elif ("bbc" in lower_last or used_platform == "bbc") and (
            "geolocation" in lower_last
            or "geo-restricted" in lower_last
            or "not available in your location" in lower_last
            or "403" in last_err
            or "country" in lower_last
        ):
            clean_err = "BBC ограничил доступ по гео/IP (нужен UK-прокси в TRACKLISTS_PROXY_URL)."
        elif "mixcloud" in lower_last and (
            "403" in last_err
            or "geo-restricted" in lower_last
            or "exclusive" in lower_last
            or "country" in lower_last
        ):
            clean_err = (
                "Mixcloud ограничил доступ с IP GitHub Actions (HTTP 403/Geo-restricted). "
                "Загрузите mixcloud_cookies в Настройках или настройте TRACKLISTS_PROXY_URL."
            )
        elif "Premieres in" in last_err:
            clean_err = "YouTube-премьера еще не началась."
        elif "Private video" in last_err:
            clean_err = "Это приватное видео YouTube."
        elif "Video unavailable" in last_err:
            clean_err = "Видео YouTube недоступно или удалено."
        raise RuntimeError(f"Не удалось скачать аудио: {clean_err}")

    if on_stage:
        on_stage("transcoding", "Обработка аудио и подготовка обложки...")

    ext = "m4a" if audio_format == "m4a" else "mp3"
    out_path = resolve_safe_download_path(dl_dir, f"{safe_id}.{ext}")
    cover_hq_path: str | None = None
    thumb_path: str | None = None
    transcode_ok = False

    try:
        duration_seconds = probe_duration_seconds(downloaded_raw)
        cover_hq_path, thumb_path = prepare_artwork_files(artwork_url, safe_id, dl_dir)
        bitrate_kbps = select_bitrate_kbps(duration_seconds, allow_large_mtproto)

        raw_size = downloaded_raw.stat().st_size
        raw_mb = raw_size / (1024 * 1024)
        target_max_bytes = 1950 * 1024 * 1024 if allow_large_mtproto else 47 * 1024 * 1024
        transport_label = "MTProto (<=1.95 GB)" if allow_large_mtproto else "Bot API (<=47 MB)"
        print(
            f"[audioPipeline] Transcoding {used_platform} raw={raw_mb:.1f}MB duration={duration_seconds}s "
            f"transport={transport_label} target={ext.upper()}@{bitrate_kbps}kbps"
        )

        is_copy_m4a = (
            audio_format == "m4a"
            and downloaded_raw.name.lower().endswith(".m4a")
            and raw_size <= target_max_bytes
        )

        args = ["ffmpeg", "-progress", "pipe:1", "-nostats", "-y", "-threads", "0", "-i", str(downloaded_raw)]
        if is_copy_m4a:
            args.extend(["-vn", "-c:a", "copy", "-movflags", "+faststart"])
        else:
            if cover_hq_path and audio_format == "mp3":
                args.extend(
                    ["-i", cover_hq_path, "-map", "0:a", "-map", "1:v", "-c:v", "mjpeg", "-disposition:v", "attached_pic"]
                )
            else:
                args.append("-vn")
            if audio_format == "m4a":
                args.extend(["-c:a", "aac", "-b:a", f"{bitrate_kbps}k", "-movflags", "+faststart"])
            else:
                args.extend(
                    ["-c:a", "libmp3lame", "-compression_level", "7", "-b:a", f"{bitrate_kbps}k", "-id3v2_version", "3"]
                )

        args.extend(
            [
                "-metadata",
                f"title={title}",
                "-metadata",
                f"artist={performer}",
                "-metadata",
                f"album={album}",
                "-metadata",
                f"genre={genre or 'Electronic'}",
                "-metadata",
                f"date={date or ''}",
                str(out_path),
            ]
        )

        label = "Запись метаданных M4A" if is_copy_m4a else f"Кодирование {ext.upper()} ({bitrate_kbps} kbps)"
        last_ff_report = [0.0]

        def _on_ff_line(line: str) -> None:
            m = re.match(r"^out_time_us=(\d+)", line)
            if m and duration_seconds > 0 and on_stage:
                now = time.monotonic()
                if now - last_ff_report[0] > 0.7:
                    last_ff_report[0] = now
                    sec = int(m.group(1)) / 1_000_000
                    pct = min(99, max(0, round((sec / duration_seconds) * 100)))
                    on_stage("transcoding", f"{label}: {pct}%")

        _run_cmd(
            args,
            timeout_s=1200 if allow_large_mtproto else 480,
            on_stdout_line=_on_ff_line,
        )

        total_size_bytes = out_path.stat().st_size if out_path.exists() else 0
        transcode_ok = True
        return PreparedAudioResult(
            audio_paths=[str(out_path)],
            cover_hq_path=cover_hq_path,
            thumb_path=thumb_path,
            duration_seconds=duration_seconds,
            bitrate_kbps=bitrate_kbps,
            total_size_bytes=total_size_bytes,
            source_platform=used_platform,
        )
    finally:
        if downloaded_raw.exists():
            downloaded_raw.unlink(missing_ok=True)
        if not transcode_ok:
            for p_str in (str(out_path), cover_hq_path, thumb_path):
                if p_str:
                    Path(p_str).unlink(missing_ok=True)
