"""Low-level Telegram Bot API HTTP transport helpers."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

from backend.core import inc_telegram_request

from .formatting import format_network_error

logger = logging.getLogger("telegram")

BOT_API_SAFE_LIMIT_BYTES = 48 * 1024 * 1024
_RETRYABLE_NET_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError,
    TimeoutError,
    OSError,
    urllib.error.URLError,
)
if httpx is not None:
    _RETRYABLE_NET_ERRORS = (*_RETRYABLE_NET_ERRORS, httpx.TransportError)


_IDEMPOTENT_METHODS = frozenset(
    {
        "getMe",
        "getChat",
        "getWebhookInfo",
        "getChatMember",
        "getChatAdministrators",
        "getUpdates",
    }
)


def _redact_token(message: str, token: str) -> str:
    if not token or not message:
        return message
    return message.replace(f"bot{token}", "bot<token>").replace(token, "<token>")


def _classify_http_status(status_code: int) -> str:
    if status_code == 429:
        return "http_429"
    if 400 <= status_code < 500:
        return "http_4xx"
    if status_code >= 500:
        return "http_5xx"
    return "error"


def telegram_request(
    token: str, method: str, body: dict[str, Any], timeout_s: float = 45.0
) -> Any:
    """Call a JSON method on the Telegram Bot API and return its ``result`` field.

    Uses ``httpx`` when installed, falling back to stdlib ``urllib``.
    Retries transient network resets up to 2 times for idempotent methods only
    so non-idempotent calls such as ``sendMessage`` never duplicate posts.
    """
    url = f"https://api.telegram.org/bot{token}/{method}"
    backoffs = (0.4, 1.0) if method in _IDEMPOTENT_METHODS else ()
    data: dict[str, Any] = {}
    status_code = 0
    for attempt in range(len(backoffs) + 1):
        try:
            if httpx is not None:
                with httpx.Client(timeout=timeout_s) as client:
                    resp = client.post(url, json=body)
                    status_code = int(resp.status_code)
                    try:
                        data = resp.json()
                    except Exception as exc:
                        inc_telegram_request(method, _classify_http_status(status_code))
                        raise RuntimeError(
                            f"Telegram API ({method}): HTTP {resp.status_code}"
                        ) from exc
            else:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=raw,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                        status_code = int(resp.status)
                        data = json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as http_err:
                    status_code = int(http_err.code)
                    err_raw = http_err.read().decode("utf-8", errors="replace")
                    try:
                        data = json.loads(err_raw)
                    except Exception as exc:
                        inc_telegram_request(method, _classify_http_status(status_code))
                        raise RuntimeError(
                            f"Telegram API ({method}): HTTP {http_err.code}"
                        ) from exc
            break
        except urllib.error.HTTPError as exc:
            inc_telegram_request(method, _classify_http_status(int(exc.code)))
            raise RuntimeError(
                f"Telegram API ({method}): HTTP {exc.code}"
            ) from exc
        except _RETRYABLE_NET_ERRORS as exc:
            if attempt >= len(backoffs):
                inc_telegram_request(method, "network")
                raise RuntimeError(
                    f"Telegram API ({method}): {_redact_token(str(exc), token)}"
                ) from exc
            time.sleep(backoffs[attempt])

    if not data.get("ok"):
        err_code = int(data.get("error_code") or status_code or 400)
        inc_telegram_request(method, _classify_http_status(err_code))
        desc = _redact_token(str(data.get("description") or "error"), token)
        raise RuntimeError(f"Telegram API ({method}): {desc}")
    inc_telegram_request(method, "ok")
    return data.get("result")


def telegram_multipart_upload(
    token: str,
    method: str,
    fields: dict[str, str],
    files: dict[str, tuple[str, str, str]],
    timeout_s: float = 900.0,
) -> Any:
    """Upload one or more files to the Telegram Bot API via multipart POST.

    Args:
        token: Telegram bot token.
        method: Bot API upload method (e.g. ``"sendAudio"``, ``"sendPhoto"``).
        fields: Form text fields.
        files: Mapping ``field_name -> (filename, local_path, mime_type)``.
        timeout_s: Upload timeout in seconds.

    Returns:
        Decoded ``result`` object from Telegram.

    Raises:
        RuntimeError: If ``httpx`` is missing or Telegram rejects the upload.
    """
    url = f"https://api.telegram.org/bot{token}/{method}"
    if httpx is None:
        raise RuntimeError("Пакет httpx не установлен (pip install httpx).")

    opened_files: list[Any] = []
    try:
        file_tuples: dict[str, tuple[str, Any, str]] = {}
        for field_name, (filename, file_path, mime) in files.items():
            fh = Path(file_path).open("rb")
            opened_files.append(fh)
            file_tuples[field_name] = (filename, fh, mime)

        try:
            with httpx.Client(timeout=httpx.Timeout(timeout_s, connect=30.0)) as client:
                resp = client.post(url, data=fields, files=file_tuples)
        except Exception as exc:
            inc_telegram_request(method, "network")
            safe_msg = _redact_token(
                format_network_error(exc, f"https://api.telegram.org/bot<token>/{method}"),
                token,
            )
            raise RuntimeError(f"Telegram API ({method}): {safe_msg}") from exc
        status_code = int(resp.status_code)
        try:
            data = resp.json()
        except Exception as exc:
            inc_telegram_request(method, _classify_http_status(status_code))
            raise RuntimeError(
                f"Telegram API ({method}): HTTP {resp.status_code}"
            ) from exc
        if not data.get("ok"):
            err_code = int(data.get("error_code") or status_code or 400)
            inc_telegram_request(method, _classify_http_status(err_code))
            desc = _redact_token(
                str(data.get("description") or f"HTTP {resp.status_code}"), token
            )
            raise RuntimeError(f"Telegram API ({method}): {desc}")
        inc_telegram_request(method, "ok")
        return data.get("result")
    finally:
        for fh in opened_files:
            try:
                fh.close()
            except OSError as exc:
                logger.debug("Failed to close upload file handle: %s", exc)


def delete_telegram_messages(
    token: str, chat_id: str | int, message_ids: list[int]
) -> int:
    """Best-effort delete of multiple messages, returning the number deleted."""
    deleted = 0
    for mid in message_ids:
        if not mid or int(mid) <= 0:
            continue
        try:
            telegram_request(
                token,
                "deleteMessage",
                {"chat_id": str(chat_id), "message_id": int(mid)},
            )
            deleted += 1
        except Exception as exc:
            err_lower = str(exc).lower()
            if "message to delete not found" in err_lower or "message_id_invalid" in err_lower:
                logger.debug(
                    "deleteMessage(%s, %s) already gone: %s",
                    chat_id,
                    mid,
                    _redact_token(str(exc), token),
                )
            else:
                logger.warning(
                    "deleteMessage(%s, %s) failed: %s",
                    chat_id,
                    mid,
                    _redact_token(str(exc), token),
                )
    return deleted


def notify_telegram_chat(token: str, chat_id: str, html_text: str) -> bool:
    """Send a best-effort HTML notification message to a chat. Returns ``True`` on success."""
    if not token or not chat_id:
        return False
    try:
        telegram_request(
            token,
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        return True
    except Exception as exc:
        logger.warning(
            "notify_telegram_chat failed chat=%s: %s",
            chat_id,
            _redact_token(
                format_network_error(
                    exc, "https://api.telegram.org/bot<token>/sendMessage"
                ),
                token,
            ),
        )
        return False


def fetch_channel_chat_info(token: str, channel_id: str) -> tuple[str, str | None]:
    """Resolve numeric channel ID and optional linked discussion chat ID.

    Args:
        token: Telegram bot token.
        channel_id: Channel ``@username`` or numeric ID.

    Returns:
        Tuple ``(numeric_channel_id, linked_chat_id)`` falling back to
        ``(channel_id, None)`` if ``getChat`` fails.
    """
    try:
        info = telegram_request(token, "getChat", {"chat_id": channel_id})
        numeric_id = str(info["id"])
        linked_id = str(info["linked_chat_id"]) if info.get("linked_chat_id") else None
        return numeric_id, linked_id
    except Exception as exc:
        logger.warning(
            "fetch_channel_chat_info(%s) failed: %s",
            channel_id,
            _redact_token(str(exc), token),
        )
        return channel_id, None
