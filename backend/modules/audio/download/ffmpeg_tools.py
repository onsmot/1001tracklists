"""Subprocess execution, ffprobe/ffmpeg helpers, artwork processing, and bitrate sizing."""

from __future__ import annotations

import base64
import logging
import math
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from collections.abc import Callable

from .security import is_safe_http_url, resolve_safe_download_path

logger = logging.getLogger("ffmpeg")


def run_cmd(
    cmd: list[str],
    timeout_s: int = 480,
    on_stdout_line: Callable[[str], None] | None = None,
) -> None:
    """Execute an external CLI command with streaming line callbacks and timeout.

    Args:
        cmd: Command and arguments list passed directly to :class:`subprocess.Popen`.
        timeout_s: Maximum wall-clock runtime in seconds before killing the process.
        on_stdout_line: Optional callback invoked for each non-empty output line.

    Raises:
        TimeoutError: If the command exceeds *timeout_s*.
        RuntimeError: If the process exits with a non-zero return code.
    """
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
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                logger.debug("Subprocess %s did not exit promptly after kill", cmd[0])
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def probe_duration_seconds(file_path: Path) -> int:
    """Probe the media duration in whole seconds via ``ffprobe``.

    Falls back to ``3600`` (1 hour) if ``ffprobe`` fails or returns invalid data.

    Args:
        file_path: Path to the local audio/video file.

    Returns:
        Positive duration in seconds.
    """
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
    except Exception as exc:
        logger.warning(
            "ffprobe failed for %s, falling back to 3600s duration: %s",
            file_path.name,
            exc,
        )
        return 3600


def load_artwork_bytes(artwork_input: str) -> bytes:
    """Load cover artwork from either a base64 ``data:image/*`` URI or HTTP(S) URL.

    Args:
        artwork_input: Data URI or public image URL.

    Returns:
        Raw image bytes within safe size bounds.

    Raises:
        ValueError: If the input is empty, forbidden, malformed, or out of size bounds.
        RuntimeError: If downloading the remote image returns a non-2xx HTTP status.
    """
    trimmed = (artwork_input or "").strip()
    if not trimmed:
        raise ValueError("Пустой адрес обложки")
    m = re.match(
        r"^data:image/(?:jpeg|jpg|png|webp|gif);base64,([A-Za-z0-9+/=]+)$",
        trimmed,
        re.I,
    )
    if m:
        raw = base64.b64decode(m.group(1))
        if len(raw) < 32 or len(raw) > 8 * 1024 * 1024:
            raise ValueError("Размер загруженного изображения должен быть до 8 МБ.")
        return raw

    safe_url = is_safe_http_url(trimmed)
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
    """Generate a high-res JPEG cover (<=1000 px) and Telegram thumbnail (<=320 px).

    Returns ``(None, None)`` on missing artwork or any processing error so cover
    issues never abort audio publication.

    Args:
        artwork_url: Remote image URL or base64 data URI.
        safe_id: Sanitized job identifier for temporary filenames.
        download_dir: Directory where generated images are written.

    Returns:
        Tuple ``(cover_hq_path, thumb_path)`` of generated JPEG paths or ``None``.
    """
    if not artwork_url:
        return None, None
    raw_path = resolve_safe_download_path(download_dir, f"{safe_id}_raw_art")
    cover_hq_path = resolve_safe_download_path(download_dir, f"{safe_id}_cover.jpg")
    thumb_path = resolve_safe_download_path(download_dir, f"{safe_id}_thumb.jpg")
    try:
        buf = load_artwork_bytes(artwork_url)
        raw_path.write_bytes(buf)
        run_cmd(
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
        run_cmd(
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
    except Exception as exc:
        art_label = "<data-uri>" if artwork_url.startswith("data:") else artwork_url
        logger.warning(
            "Artwork preparation failed for %s (%s): %s", safe_id, art_label, exc
        )
        for p in (cover_hq_path, thumb_path):
            try:
                p.unlink(missing_ok=True)
            except OSError as rm_exc:
                logger.debug("Could not remove partial artwork file %s: %s", p, rm_exc)
        return None, None
    finally:
        if raw_path.exists():
            try:
                raw_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Could not remove temp artwork file %s: %s", raw_path, exc)


def select_bitrate_kbps(duration_seconds: int, allow_large_mtproto: bool) -> int:
    """Pick the highest audio bitrate that fits Telegram's size budget.

    Uses a 1950 MB budget for MTProto uploads and a 47 MB budget for Bot API.

    Args:
        duration_seconds: Audio length in seconds.
        allow_large_mtproto: Whether Telethon MTProto uploads (>50 MB) are available.

    Returns:
        Target bitrate in kbps (minimum ``24``).
    """
    target_max_bytes = 1950 * 1024 * 1024 if allow_large_mtproto else 47 * 1024 * 1024
    dur = max(1, duration_seconds)
    max_safe_kbps = math.floor((target_max_bytes * 8) / (dur * 1000))
    ladder = (
        [320, 256, 192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32, 24]
        if allow_large_mtproto
        else [192, 160, 128, 112, 96, 80, 64, 56, 48, 40, 32, 24]
    )
    return next((b for b in ladder if b <= max_safe_kbps), 24)


# Backwards-compatible private alias
_run_cmd = run_cmd
