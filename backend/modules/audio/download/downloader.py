"""High-level audio download and ffmpeg transcoding orchestrator."""

from __future__ import annotations

import logging
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Callable

from backend.core import (
    BOT_API_TRANSCODE_BUDGET_BYTES,
    MTPROTO_SAFE_LIMIT_BYTES,
    MediaSource,
    env_str,
    inc_audio_download,
)

from .bbc import (
    download_bbc_stream_fallback,
    normalize_bbc_url,
    resolve_bbc_audio_stream,
)
from .ffmpeg_tools import (
    prepare_artwork_files,
    probe_duration_seconds,
    run_cmd,
    select_bitrate_kbps,
)
from .hearthis import download_direct_audio_stream, resolve_hearthis_audio_candidates
from .security import (
    BROWSER_USER_AGENT,
    resolve_safe_download_path,
    sanitize_job_file_id,
    validate_external_media_url,
)
from .strategies import (
    build_download_strategies,
    find_yt_dlp_cmd,
    inspect_youtube_cookies_file,
)

logger = logging.getLogger("audioPipeline")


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
        bgutil_base = env_str("BGUTIL_BASE_URL").rstrip("/")
        if bgutil_base and bgutil_base.lower().startswith(("http://", "https://")):
            args.extend(
                ["--extractor-args", f"youtubepot-bgutilhttp:base_url={bgutil_base}"]
            )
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
            # Cap source bitrate when uploading via Bot API to avoid pulling huge files
            # that will immediately be re-encoded below 47 MB anyway.
            "bestaudio/best"
            if allow_large_mtproto
            else "bestaudio[abr<=128]/bestaudio/best",
            "-o",
            out_template,
            yt_target,
        ]
    )
    return args


def _format_download_error(
    last_err: str, used_platform: str, youtube_cookies_path: str | None
) -> str:
    clean_err = last_err or "источник недоступен"
    lower_last = last_err.lower()
    if "Sign in to confirm" in last_err or "LOGIN_REQUIRED" in last_err:
        insp = (
            inspect_youtube_cookies_file(youtube_cookies_path)
            if youtube_cookies_path
            else None
        )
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
        return (
            "BBC ограничил доступ по гео/IP (нужен UK-прокси в TRACKLISTS_PROXY_URL)."
        )
    if "mixcloud" in lower_last and (
        "403" in last_err
        or "geo-restricted" in lower_last
        or "exclusive" in lower_last
        or "country" in lower_last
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


def _try_hearthis_direct(
    *,
    safe_media_url: str,
    dl_dir: Path,
    safe_id: str,
    source: MediaSource,
    allow_large_mtproto: bool,
    on_stage: Callable[[str, str], None] | None,
) -> tuple[Path | None, str, str]:
    logger.info("Trying direct HearThis.at stream resolution for %s", safe_media_url)
    candidates_ht, canon_ht = resolve_hearthis_audio_candidates(safe_media_url)
    yt_target = canon_ht or safe_media_url
    last_err = ""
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
            logger.info("Downloaded HearThis.at direct stream cleanly (%s)", stream_url)
            return direct_path, yt_target, ""
        except Exception as direct_exc:
            last_err = str(direct_exc)
            logger.warning(
                "HearThis.at direct stream failed (%s): %s", stream_url, last_err
            )
            direct_path.unlink(missing_ok=True)
    logger.info("Falling back to yt-dlp for HearThis.at target: %s", yt_target)
    return None, yt_target, last_err


def _run_yt_dlp_strategies(
    *,
    source: MediaSource,
    yt_target: str,
    platform_kind: str,
    is_youtube: bool,
    is_mixcloud: bool,
    is_bbc: bool,
    yt_ck: str | None,
    mc_ck: str | None,
    eff_proxy: str,
    yt_dlp_base: list[str],
    plugins_dir: Path,
    has_plugins_dir: bool,
    allow_large_mtproto: bool,
    dl_dir: Path,
    safe_id: str,
    out_template: str,
    on_stage: Callable[[str, str], None] | None,
) -> tuple[Path | None, str]:
    strategies = build_download_strategies(
        platform_kind=platform_kind,
        yt_ck=yt_ck,
        mc_ck=mc_ck,
        eff_proxy=eff_proxy,
    )
    last_err = ""
    for s_idx, strat in enumerate(strategies):
        isolated_ck: Path | None = None
        if strat["cookies"] and Path(strat["cookies"]).exists():
            # Copy cookies per attempt because yt-dlp mutates the jar on exit.
            tag = "mc" if is_mixcloud else "yt"
            isolated_ck = resolve_safe_download_path(
                dl_dir, f"{safe_id}_{tag}_cookies_{s_idx}.txt"
            )
            shutil.copyfile(strat["cookies"], isolated_ck)
        try:
            if s_idx > 0:
                logger.info(
                    "Retrying %s with strategy: %s", source.platform, strat["label"]
                )
                if on_stage:
                    on_stage(
                        "downloading", f"Повтор {source.label} ({strat['label']})..."
                    )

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
                    if now - last_pct_report[0] > 2.5:
                        last_pct_report[0] = now
                        speed = f" · {m.group(3)}" if m.group(3) else ""
                        on_stage(
                            "downloading",
                            f"Загрузка с {source.label}: {m.group(1)} ({m.group(2)}{speed})",
                        )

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
                return found[0], ""
        except Exception as strat_exc:
            last_err = str(strat_exc)
            retryable = _is_retryable_strategy_error(last_err)
            if s_idx + 1 >= len(strategies):
                logger.warning(
                    "Strategy %s failed (final, retryable=%s): %s",
                    strat["label"],
                    retryable,
                    last_err[:180],
                )
            else:
                logger.warning(
                    "Strategy %s failed (retryable=%s), trying next: %s",
                    strat["label"],
                    retryable,
                    last_err[:180],
                )
        finally:
            if isolated_ck and isolated_ck.exists():
                isolated_ck.unlink(missing_ok=True)
    return None, last_err


def _try_bbc_fallback(
    *,
    bbc_pid: str,
    eff_proxy: str,
    dl_dir: Path,
    safe_id: str,
    source: MediaSource,
    allow_large_mtproto: bool,
    on_stage: Callable[[str, str], None] | None,
) -> tuple[Path | None, str]:
    last_err = ""
    # Try direct BBC API before consuming proxy bandwidth.
    proxy_attempts = [""] + ([eff_proxy] if eff_proxy else [])
    for fb_proxy in proxy_attempts:
        fb_tag = "proxy+bbc-api" if fb_proxy else "bbc-api"
        fb_path: Path | None = None
        try:
            logger.info(
                "Trying BBC mediaselector fallback (%s) for pid=%s", fb_tag, bbc_pid
            )
            if on_stage:
                on_stage(
                    "downloading",
                    f"Резервное подключение к {source.label} ({fb_tag})...",
                )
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
            logger.info(
                "Downloaded BBC stream via %s (%s, %s)",
                fb_tag,
                resolved.get("mediaset"),
                resolved.get("kind"),
            )
            return fb_path, ""
        except Exception as fb_exc:
            last_err = str(fb_exc)
            logger.warning("BBC fallback (%s) failed: %s", fb_tag, last_err)
            if fb_path and fb_path.exists():
                fb_path.unlink(missing_ok=True)
    return None, last_err


def _log_download_target(
    *,
    source: MediaSource,
    yt_target: str,
    is_youtube: bool,
    is_mixcloud: bool,
    is_bbc: bool,
    yt_ck: str | None,
    mc_ck: str | None,
    bbc_pid: str | None,
    eff_proxy: str,
) -> None:
    if is_youtube:
        cookie_info = inspect_youtube_cookies_file(yt_ck) if yt_ck else None
        ck_msg = (
            f"optional fallback ({cookie_info['total_rows']} rows, ytRows={cookie_info['youtube_rows']}, auth={cookie_info['has_auth_cookies']})"
            if cookie_info
            else "none (no-cookies mode)"
        )
        logger.info(
            "YouTube download target=%s cookies=%s proxy=%s",
            yt_target,
            ck_msg,
            "configured" if eff_proxy else "none",
        )
    elif is_mixcloud:
        logger.info(
            "Mixcloud download target=%s cookies=%s proxy=%s",
            yt_target,
            "optional fallback" if mc_ck else "none (no-cookies mode)",
            "configured" if eff_proxy else "none",
        )
    elif is_bbc:
        logger.info(
            "BBC Sounds download target=%s pid=%s proxy=%s",
            yt_target,
            bbc_pid or "unknown",
            "configured" if eff_proxy else "none",
        )
    else:
        logger.info("Running yt-dlp for %s (%s)", source.platform, yt_target)


def _download_single_source(
    *,
    source: MediaSource,
    dl_dir: Path,
    safe_id: str,
    yt_dlp_base: list[str],
    plugins_dir: Path,
    has_plugins_dir: bool,
    allow_large_mtproto: bool,
    youtube_cookies_path: str | None,
    mixcloud_cookies_path: str | None,
    proxy_url: str,
    on_stage: Callable[[str, str], None] | None,
) -> tuple[Path | None, str, str]:
    safe_media_url = validate_external_media_url(source.url)
    out_template = str(resolve_safe_download_path(dl_dir, f"{safe_id}_src.%(ext)s"))
    yt_target = safe_media_url
    last_err = ""

    is_hearthis = (
        source.platform == "hearthis"
        or "hearthis.at" in safe_media_url
        or "hearthis.app" in safe_media_url
    )
    if is_hearthis:
        direct_path, yt_target, ht_err = _try_hearthis_direct(
            safe_media_url=safe_media_url,
            dl_dir=dl_dir,
            safe_id=safe_id,
            source=source,
            allow_large_mtproto=allow_large_mtproto,
            on_stage=on_stage,
        )
        if direct_path:
            return direct_path, "hearthis", ""
        last_err = ht_err

    is_youtube = (
        source.platform == "youtube"
        or "youtube.com" in yt_target
        or "youtu.be" in yt_target
    )
    is_mixcloud = source.platform == "mixcloud" or "mixcloud.com" in yt_target
    is_bbc = (
        source.platform == "bbc" or "bbc.co.uk" in yt_target or "bbc.com" in yt_target
    )
    bbc_pid: str | None = None
    if is_bbc:
        yt_target, bbc_pid = normalize_bbc_url(yt_target)

    yt_ck = youtube_cookies_path if is_youtube else None
    mc_ck = mixcloud_cookies_path if is_mixcloud else None
    eff_proxy = proxy_url if (is_youtube or is_mixcloud or is_bbc) else ""
    _log_download_target(
        source=source,
        yt_target=yt_target,
        is_youtube=is_youtube,
        is_mixcloud=is_mixcloud,
        is_bbc=is_bbc,
        yt_ck=yt_ck,
        mc_ck=mc_ck,
        bbc_pid=bbc_pid,
        eff_proxy=eff_proxy,
    )

    platform_kind = (
        "youtube"
        if is_youtube
        else "mixcloud"
        if is_mixcloud
        else "bbc"
        if is_bbc
        else source.platform
    )
    downloaded_raw, ytdlp_err = _run_yt_dlp_strategies(
        source=source,
        yt_target=yt_target,
        platform_kind=platform_kind,
        is_youtube=is_youtube,
        is_mixcloud=is_mixcloud,
        is_bbc=is_bbc,
        yt_ck=yt_ck,
        mc_ck=mc_ck,
        eff_proxy=eff_proxy,
        yt_dlp_base=yt_dlp_base,
        plugins_dir=plugins_dir,
        has_plugins_dir=has_plugins_dir,
        allow_large_mtproto=allow_large_mtproto,
        dl_dir=dl_dir,
        safe_id=safe_id,
        out_template=out_template,
        on_stage=on_stage,
    )
    if downloaded_raw:
        return downloaded_raw, source.platform, ""
    if ytdlp_err:
        last_err = ytdlp_err

    if is_bbc and bbc_pid:
        bbc_path, bbc_err = _try_bbc_fallback(
            bbc_pid=bbc_pid,
            eff_proxy=eff_proxy,
            dl_dir=dl_dir,
            safe_id=safe_id,
            source=source,
            allow_large_mtproto=allow_large_mtproto,
            on_stage=on_stage,
        )
        if bbc_path:
            return bbc_path, "bbc", ""
        if bbc_err:
            last_err = bbc_err

    return None, source.platform, last_err


def _is_transient_download_error(err: Exception | None, message: str) -> bool:
    if isinstance(err, (TimeoutError, ConnectionError, OSError)):
        return True
    lower_err = (message or "").lower()
    return any(
        marker in lower_err
        for marker in (
            "timed out",
            "timeout",
            "connection reset",
            "temporary failure",
            "http error 502",
            "http error 503",
            "http error 504",
            "502",
            "503",
            "504",
        )
    )


def _cleanup_leftover_sources(dl_dir: Path, safe_id: str) -> None:
    for leftover in dl_dir.glob(f"{safe_id}_src.*"):
        leftover.unlink(missing_ok=True)


def _build_ffmpeg_args(
    *,
    downloaded_raw: Path,
    out_path: Path,
    audio_format: str,
    is_copy_m4a: bool,
    cover_hq_path: str | None,
    bitrate_kbps: int,
    title: str,
    performer: str,
    album: str,
    genre: str,
    date: str,
) -> list[str]:
    args = [
        "ffmpeg",
        "-progress",
        "pipe:1",
        "-nostats",
        "-y",
        "-threads",
        "0",
        "-i",
        str(downloaded_raw),
    ]
    if is_copy_m4a:
        args.extend(["-vn", "-c:a", "copy", "-movflags", "+faststart"])
    else:
        if cover_hq_path and audio_format == "mp3":
            args.extend(
                [
                    "-i",
                    cover_hq_path,
                    "-map",
                    "0:a",
                    "-map",
                    "1:v",
                    "-c:v",
                    "mjpeg",
                    "-disposition:v",
                    "attached_pic",
                ]
            )
        else:
            args.append("-vn")
        if audio_format == "m4a":
            args.extend(
                [
                    "-c:a",
                    "aac",
                    "-b:a",
                    f"{bitrate_kbps}k",
                    "-movflags",
                    "+faststart",
                ]
            )
        else:
            args.extend(
                [
                    "-c:a",
                    "libmp3lame",
                    "-compression_level",
                    "7",
                    "-b:a",
                    f"{bitrate_kbps}k",
                    "-id3v2_version",
                    "3",
                ]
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
    return args


def _transcode_audio(
    *,
    downloaded_raw: Path,
    used_platform: str,
    dl_dir: Path,
    safe_id: str,
    audio_format: str,
    title: str,
    performer: str,
    album: str,
    genre: str,
    date: str,
    artwork_url: str,
    allow_large_mtproto: bool,
    on_stage: Callable[[str, str], None] | None,
) -> PreparedAudioResult:
    if on_stage:
        on_stage("transcoding", "Обработка аудио и подготовка обложки...")

    ext = "m4a" if audio_format == "m4a" else "mp3"
    out_path = resolve_safe_download_path(dl_dir, f"{safe_id}.{ext}")
    cover_hq_path: str | None = None
    thumb_path: str | None = None
    transcode_ok = False

    try:
        duration_seconds = probe_duration_seconds(downloaded_raw)
        if 0 < duration_seconds < 180:
            raise RuntimeError(
                f"Downloaded audio is too short ({duration_seconds}s) from {used_platform} — refusing stub/preview"
            )
        cover_hq_path, thumb_path = prepare_artwork_files(artwork_url, safe_id, dl_dir)
        bitrate_kbps = select_bitrate_kbps(duration_seconds, allow_large_mtproto)

        raw_size = downloaded_raw.stat().st_size
        raw_mb = raw_size / (1024 * 1024)
        # Leave headroom below Telegram's hard upload limits (2 GB MTProto, 50 MB Bot API).
        target_max_bytes = (
            MTPROTO_SAFE_LIMIT_BYTES
            if allow_large_mtproto
            else BOT_API_TRANSCODE_BUDGET_BYTES
        )
        transport_label = (
            "MTProto (<=1.95 GB)" if allow_large_mtproto else "Bot API (<=47 MB)"
        )
        logger.info(
            "Transcoding %s raw=%.1fMB duration=%ss transport=%s target=%s@%skbps",
            used_platform,
            raw_mb,
            duration_seconds,
            transport_label,
            ext.upper(),
            bitrate_kbps,
        )

        # Stream-copy M4A when already within the target limit to skip lossy re-encoding.
        is_copy_m4a = (
            audio_format == "m4a"
            and downloaded_raw.name.lower().endswith(".m4a")
            and raw_size <= target_max_bytes
        )
        args = _build_ffmpeg_args(
            downloaded_raw=downloaded_raw,
            out_path=out_path,
            audio_format=audio_format,
            is_copy_m4a=is_copy_m4a,
            cover_hq_path=cover_hq_path,
            bitrate_kbps=bitrate_kbps,
            title=title,
            performer=performer,
            album=album,
            genre=genre,
            date=date,
        )

        label = (
            "Запись метаданных M4A"
            if is_copy_m4a
            else f"Кодирование {ext.upper()} ({bitrate_kbps} kbps)"
        )
        last_ff_report = [0.0]

        def _on_ff_line(line: str) -> None:
            m = re.match(r"^out_time_us=(\d+)", line)
            if m and duration_seconds > 0 and on_stage:
                now = time.monotonic()
                if now - last_ff_report[0] > 2.5:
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
        # Remove raw source regardless of outcome; drop partial outputs only on failure.
        downloaded_raw.unlink(missing_ok=True)
        if not transcode_ok:
            for p_str in (str(out_path), cover_hq_path, thumb_path):
                if p_str:
                    Path(p_str).unlink(missing_ok=True)


def _download_source_with_retry(
    *,
    source: MediaSource,
    dl_dir: Path,
    safe_id: str,
    yt_dlp_base: list[str],
    plugins_dir: Path,
    has_plugins_dir: bool,
    allow_large_mtproto: bool,
    youtube_cookies_path: str | None,
    mixcloud_cookies_path: str | None,
    proxy_url: str,
    on_stage: Callable[[str, str], None] | None,
) -> tuple[Path | None, str, str]:
    used_platform = source.platform
    last_err = ""
    for attempt in (1, 2):
        downloaded_raw: Path | None = None
        caught_err: Exception | None = None
        try:
            if on_stage:
                on_stage(
                    "downloading",
                    f"Подключение к {source.label}{' (повтор)' if attempt > 1 else ''}...",
                )
            downloaded_raw, used_platform, err = _download_single_source(
                source=source,
                dl_dir=dl_dir,
                safe_id=safe_id,
                yt_dlp_base=yt_dlp_base,
                plugins_dir=plugins_dir,
                has_plugins_dir=has_plugins_dir,
                allow_large_mtproto=allow_large_mtproto,
                youtube_cookies_path=youtube_cookies_path,
                mixcloud_cookies_path=mixcloud_cookies_path,
                proxy_url=proxy_url,
                on_stage=on_stage,
            )
            if err:
                last_err = err
            if downloaded_raw:
                return downloaded_raw, used_platform, last_err
        except Exception as err:
            caught_err = err
            last_err = str(err)
        finally:
            if not downloaded_raw:
                _cleanup_leftover_sources(dl_dir, safe_id)

        if caught_err is None and not last_err:
            break
        will_retry = attempt < 2 and (
            _is_transient_download_error(caught_err, last_err)
            or _is_retryable_strategy_error(last_err)
        )
        logger.warning(
            "Audio download attempt %d failed platform=%s retry=%s: %s",
            attempt,
            used_platform or "unknown",
            will_retry,
            last_err,
        )
        if not will_retry:
            break
    return None, used_platform, last_err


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
    """Download audio from candidate sources and transcode it for Telegram."""
    root_dir = Path.cwd()
    dl_dir = (data_dir or root_dir / "data") / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    safe_id = sanitize_job_file_id(job_id)

    yt_dlp_base = find_yt_dlp_cmd(root_dir)
    plugins_dir = root_dir / "bin" / "ytdlp-plugins"
    has_plugins_dir = plugins_dir.exists()

    # Try explicitly downloadable sources first; keep non-downloadable ones as fallback.
    ordered = [s for s in media_sources if s.downloadable] + [
        s for s in media_sources if not s.downloadable
    ]
    if not ordered:
        raise RuntimeError(
            "На странице этого треклиста не найдены ссылки на аудиопоток (SoundCloud / BBC Sounds / YouTube / Mixcloud / HearThis)."
        )

    downloaded_raw: Path | None = None
    used_platform = ordered[0].platform
    last_err = ""

    for source in ordered:
        downloaded_raw, used_platform, err = _download_source_with_retry(
            source=source,
            dl_dir=dl_dir,
            safe_id=safe_id,
            yt_dlp_base=yt_dlp_base,
            plugins_dir=plugins_dir,
            has_plugins_dir=has_plugins_dir,
            allow_large_mtproto=allow_large_mtproto,
            youtube_cookies_path=youtube_cookies_path,
            mixcloud_cookies_path=mixcloud_cookies_path,
            proxy_url=proxy_url,
            on_stage=on_stage,
        )
        if err:
            last_err = err
        if downloaded_raw:
            break

    if not downloaded_raw or not downloaded_raw.exists():
        lower_last = (last_err or "").lower()
        if re.search(r"\bhttp(?:\s+error)?\s*403\b|\b403\s+forbidden\b", lower_last):
            outcome = "http_403"
        elif "timeout" in lower_last or "timed out" in lower_last:
            outcome = "timeout"
        else:
            outcome = "error"
        inc_audio_download(used_platform or "unknown", outcome)
        clean_err = _format_download_error(
            last_err, used_platform, youtube_cookies_path
        )
        raise RuntimeError(f"Не удалось скачать аудио: {clean_err}")
    inc_audio_download(used_platform or "unknown", "ok")

    return _transcode_audio(
        downloaded_raw=downloaded_raw,
        used_platform=used_platform,
        dl_dir=dl_dir,
        safe_id=safe_id,
        audio_format=audio_format,
        title=title,
        performer=performer,
        album=album,
        genre=genre,
        date=date,
        artwork_url=artwork_url,
        allow_large_mtproto=allow_large_mtproto,
        on_stage=on_stage,
    )
