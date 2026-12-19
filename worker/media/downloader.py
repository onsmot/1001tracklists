"""High-level audio download and ffmpeg transcoding orchestrator."""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..models import MediaSource
from .bbc import download_bbc_stream_fallback, normalize_bbc_url, resolve_bbc_audio_stream
from .ffmpeg_tools import prepare_artwork_files, probe_duration_seconds, run_cmd, select_bitrate_kbps
from .hearthis import download_direct_audio_stream, resolve_hearthis_audio_candidates
from .security import (
    BROWSER_USER_AGENT,
    resolve_safe_download_path,
    sanitize_job_file_id,
    validate_external_media_url,
)
from .strategies import build_download_strategies, find_yt_dlp_cmd, inspect_youtube_cookies_file


@dataclass
class PreparedAudioResult:
    """Result returned by :func:`download_and_prepare_audio` after transcoding."""

    audio_paths: list[str]
    cover_hq_path: str | None
    thumb_path: str | None
    duration_seconds: int
    bitrate_kbps: int
    total_size_bytes: int
    source_platform: str


def _is_retryable_strategy_error(message: str) -> bool:
    lower = message.lower()
    markers = (
        "sign in to confirm",
        "http error 403",
        "login_required",
        "geo-restricted",
        "geolocation",
        "not available in your location",
        "country",
        "requested format is not available",
        "bot",
        "po token",
        "nsig",
        "signature extraction",
        "429",
        "too many requests",
    )
    return any(m in lower for m in markers)


def _build_yt_dlp_args(
    *,
    yt_dlp_base: list[str],
    plugins_dir: Path,
    has_plugins_dir: bool,
    is_youtube: bool,
    is_mixcloud: bool,
    is_bbc: bool,
    strat: dict[str, Any],
    eff_proxy: str,
    isolated_ck: Path | None,
    allow_large_mtproto: bool,
    out_template: str,
    yt_target: str,
) -> list[str]:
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
    return args


def _format_download_error(last_err: str, used_platform: str, youtube_cookies_path: str | None) -> str:
    clean_err = last_err or "источник недоступен"
    lower_last = last_err.lower()
    if "Sign in to confirm" in last_err or "LOGIN_REQUIRED" in last_err:
        insp = inspect_youtube_cookies_file(youtube_cookies_path) if youtube_cookies_path else None
        if not insp:
            return (
                "YouTube ограничил загрузку с серверного IP (нужен bgutil/прокси или опциональный cookies.txt). "
                "Попробуйте другой источник (SoundCloud / Apple Podcasts / BBC) или задайте TRACKLISTS_PROXY_URL."
            )
        if not insp["has_auth_cookies"]:
            return (
                f"В загруженном cookies.txt ({insp['total_rows']} строк) отсутствуют авторизованные cookie YouTube "
                "(LOGIN_INFO/SAPISID/SID). Экспортируйте cookies заново в окне Инкогнито через youtube.com/robots.txt."
            )
        return f"YouTube отклонил сессию с IP VPS, несмотря на cookies ({insp['total_rows']} строк)."
    if ("bbc" in lower_last or used_platform == "bbc") and (
        "geolocation" in lower_last
        or "geo-restricted" in lower_last
        or "not available in your location" in lower_last
        or "403" in last_err
        or "country" in lower_last
    ):
        return "BBC ограничил доступ по гео/IP (нужен UK-прокси в TRACKLISTS_PROXY_URL)."
    if "mixcloud" in lower_last and (
        "403" in last_err or "geo-restricted" in lower_last or "exclusive" in lower_last or "country" in lower_last
    ):
        return (
            "Mixcloud ограничил доступ с IP VPS (HTTP 403/Geo-restricted). "
            "Загрузите mixcloud_cookies в Настройках или настройте TRACKLISTS_PROXY_URL."
        )
    if "Premieres in" in last_err:
        return "YouTube-премьера еще не началась."
    if "Private video" in last_err:
        return "Это приватное видео YouTube."
    if "Video unavailable" in last_err:
        return "Видео YouTube недоступно или удалено."
    return clean_err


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
    """Download audio from candidate sources and transcode it for Telegram.

    Tries HearThis direct streams first, then ordered ``yt-dlp`` strategies
    (with ``bgutil`` PO-token support for YouTube), and finally BBC
    mediaselector fallback. Always cleans up raw source files on exit.

    Args:
        job_id: Unique job identifier used to namespace temporary files.
        media_sources: Prioritized list of candidate :class:`~worker.models.MediaSource`.
        audio_format: Target container format (``"mp3"`` or ``"m4a"``).
        title: ID3/MP4 track title metadata.
        performer: Artist/DJ performer metadata.
        album: Album metadata.
        genre: Genre metadata string.
        date: Release date string.
        artwork_url: Remote image URL or data URI for cover/thumbnail generation.
        allow_large_mtproto: If ``True``, targets MTProto's ~1.95 GB budget.
        youtube_cookies_path: Optional YouTube Netscape cookie file path.
        mixcloud_cookies_path: Optional Mixcloud Netscape cookie file path.
        proxy_url: Optional HTTP(S) proxy URL.
        data_dir: Base data directory (defaults to ``./data``).
        on_stage: Optional progress callback ``(stage, message)``.

    Returns:
        :class:`PreparedAudioResult` containing local file paths and metadata.

    Raises:
        RuntimeError: If no source yields a valid audio file or transcoding fails.
    """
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

                        args = _build_yt_dlp_args(
                            yt_dlp_base=yt_dlp_base,
                            plugins_dir=plugins_dir,
                            has_plugins_dir=has_plugins_dir,
                            is_youtube=is_youtube,
                            is_mixcloud=is_mixcloud,
                            is_bbc=is_bbc,
                            strat=strat,
                            eff_proxy=eff_proxy,
                            isolated_ck=isolated_ck,
                            allow_large_mtproto=allow_large_mtproto,
                            out_template=out_template,
                            yt_target=yt_target,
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

                        run_cmd(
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
                        retryable = _is_retryable_strategy_error(last_err)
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
        clean_err = _format_download_error(last_err, used_platform, youtube_cookies_path)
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

        run_cmd(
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
