"""Telegram Bot API client, caption formatting, and channel/comment publisher."""

from __future__ import annotations

import html as html_lib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

from .models import (
    AppSettings,
    PublishedRecord,
    TelegramTracklistTarget,
    TrackItem,
    TracklistDetails,
)
from .mtproto_client import send_audio_via_mtproto
from .scraper import format_cue_seconds, parse_cue_text_to_seconds, sanitize_tracklist_cues

BOT_API_SAFE_LIMIT_BYTES = 48 * 1024 * 1024


def format_network_error(err: BaseException | str | None, target_url: str | None = None) -> str:
    if err is None:
        return f"[{target_url}] unknown error" if target_url else "unknown error"
    parts: list[str] = []
    if target_url:
        parts.append(f"target: {target_url}")
    if isinstance(err, BaseException):
        parts.append(f"error: {type(err).__name__}: {err}")
        cause = getattr(err, "__cause__", None) or getattr(err, "__context__", None)
        if cause:
            parts.append(f"cause: {type(cause).__name__}: {cause}")
    else:
        parts.append(f"error: {err}")
    return " | ".join(parts)


def delete_telegram_messages(token: str, chat_id: str | int, message_ids: list[int]) -> int:
    deleted = 0
    for mid in message_ids:
        if not mid or int(mid) <= 0:
            continue
        try:
            telegram_request(token, "deleteMessage", {"chat_id": str(chat_id), "message_id": int(mid)})
            deleted += 1
        except Exception:
            pass
    return deleted


def escape_html(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def genre_hashtags(genres: str) -> str:
    if not genres:
        return ""
    tags: list[str] = []
    for part in re.split(r"[,/]", genres):
        cleaned = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ]", "", part.strip())
        if cleaned:
            tags.append(f"#{cleaned}")
        if len(tags) >= 4:
            break
    return " ".join(tags)


def format_track_prefix(tr: TrackItem, index: int) -> str:
    if tr.cue_formatted:
        return tr.cue_formatted
    cleaned = tr.position.strip().rstrip(".")
    if not cleaned:
        return f"{index + 1:02d}."
    if re.fullmatch(r"\d+", cleaned):
        return f"{cleaned}."
    return cleaned


def has_tracklist_timecodes(tracks: list[TrackItem]) -> bool:
    sanitized = sanitize_tracklist_cues(tracks)
    return any(
        (t.cue_seconds is not None and t.cue_seconds > 0)
        or (bool(t.cue_formatted) and t.cue_formatted not in ("00:00", "0:00"))
        for t in sanitized
    )


def compact_tracks_text(text: str, max_html_len: int = 1010) -> tuple[str, int]:
    lines = [l.strip() for l in re.split(r"\r?\n", text or "") if l.strip()]
    if not lines:
        return text, 0

    cleaned_lines: list[str] = []
    for line in lines:
        cue_m = re.match(r"^([\[(]?\d{1,3}:\d{2}(?::\d{2})?[\])]?)\s+(.+)$", line)
        num_m = re.match(r"^(\d{1,3}[.)])\s+(.+)$", line)
        prefix = cue_m.group(1) if cue_m else (num_m.group(1) if num_m else "")
        title = cue_m.group(2).strip() if cue_m else (num_m.group(2).strip() if num_m else line)
        title = re.sub(
            r'\s*\((?:Original|Extended|Club|Vocal|Dub|Radio|Album|Remastered|12")\s+Mix\)',
            "",
            title,
            flags=re.I,
        )
        title = re.sub(
            r"\s*-\s*(?:Original|Extended|Club|Vocal|Dub|Radio|Album)\s+Mix$",
            "",
            title,
            flags=re.I,
        )
        title = re.sub(
            r"\s*\[(?:1001Tracklists|Exclusive|World Premiere|Free Download)\]",
            "",
            title,
            flags=re.I,
        )
        title = re.sub(r"\s*\((?:feat\.|ft\.)\s*([^)]+)\)", r" ft. \1", title, flags=re.I)
        title = re.sub(r"\s{2,}", " ", title).strip()
        cleaned_lines.append(f"{prefix} {title}" if prefix else title)

    def _html_len(track_lines: list[str]) -> int:
        has_hdr = any("Треклист:" in l for l in track_lines)
        return (
            len("\n".join(track_lines))
            if has_hdr
            else len("\n".join(["<b>Треклист:</b>", *track_lines]))
        )

    if _html_len(cleaned_lines) <= max_html_len:
        return "\n".join(cleaned_lines), 0

    best_k = len(cleaned_lines)
    for k in range(len(cleaned_lines) - 1, 0, -1):
        omitted = len(cleaned_lines) - k
        word = "трек" if omitted == 1 else ("трека" if omitted < 5 else "треков")
        suffix = f"...и ещё {omitted} {word}"
        if _html_len([*cleaned_lines[:k], suffix]) <= max_html_len:
            best_k = k
            break

    omitted = len(cleaned_lines) - best_k
    word = "трек" if omitted == 1 else ("трека" if omitted < 5 else "треков")
    suffix = f"...и ещё {omitted} {word}"
    return "\n".join([*cleaned_lines[:best_k], suffix]), omitted


def build_telegram_post_texts(
    *,
    url: str,
    date: str,
    genres: str,
    tracks: list[TrackItem],
    settings: AppSettings,
) -> tuple[str, str, str]:
    lines: list[str] = []
    if settings.include_genres_hashtags and genres:
        tags = genre_hashtags(genres)
        if tags:
            lines.append(tags)

    meta_parts: list[str] = []
    if date:
        meta_parts.append(escape_html(date))
    if settings.include_source_link:
        meta_parts.append(f'<a href="{escape_html(url)}">1001Tracklists</a>')
    if settings.custom_footer.strip():
        meta_parts.append(escape_html(settings.custom_footer.strip()))
    if meta_parts:
        lines.append(" · ".join(meta_parts))

    header_html = "\n".join(lines)

    # CRITICAL: Timecodes MUST be plain text (never inside <code>...</code>) so Telegram turns them into clickable seek links!
    sanitized_tracks = sanitize_tracklist_cues(tracks)
    track_lines: list[str] = []
    if sanitized_tracks:
        track_lines.append("<b>Треклист:</b>")
        for idx, tr in enumerate(sanitized_tracks):
            prefix = format_track_prefix(tr, idx)
            track_lines.append(f"{escape_html(prefix)} {escape_html(tr.title)}")

    tracklist_html = "\n".join(track_lines)
    full_caption_html = "\n\n".join(p for p in (header_html, tracklist_html) if p)
    return header_html, tracklist_html, full_caption_html


def split_telegram_chunks(text: str, max_len: int = 4000) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > max_len:
            if current:
                chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def telegram_request(
    token: str, method: str, body: dict[str, Any], timeout_s: float = 45.0
) -> Any:
    url = f"https://api.telegram.org/bot{token}/{method}"
    if httpx is not None:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.post(url, json=body)
            data = resp.json()
    else:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=raw, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as http_err:
            err_raw = http_err.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(err_raw)
            except Exception as exc:
                raise RuntimeError(f"Telegram API ({method}): HTTP {http_err.code}") from exc

    if not data.get("ok"):
        raise RuntimeError(f"Telegram API ({method}): {data.get('description') or 'error'}")
    return data.get("result")


def telegram_multipart_upload(
    token: str,
    method: str,
    fields: dict[str, str],
    files: dict[str, tuple[str, str, str]],  # field -> (filename, path, mime)
    timeout_s: float = 900.0,
) -> Any:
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

        with httpx.Client(timeout=httpx.Timeout(timeout_s, connect=30.0)) as client:
            resp = client.post(url, data=fields, files=file_tuples)
            data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API ({method}): {data.get('description') or f'HTTP {resp.status_code}'}")
        return data.get("result")
    finally:
        for fh in opened_files:
            try:
                fh.close()
            except Exception:
                pass


def notify_telegram_chat(token: str, chat_id: str, html_text: str) -> None:
    if not token or not chat_id:
        return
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
    except Exception as exc:
        print(
            f"[gh-worker] notify_telegram_chat failed: "
            f"{format_network_error(exc, 'https://api.telegram.org/bot<token>/sendMessage')}"
        )


def _send_single_audio(
    *,
    token: str,
    channel_id: str,
    audio_path: str,
    thumb_path: str | None,
    title: str,
    performer: str,
    duration_seconds: int,
    caption: str,
    reply_to_id: int | None = None,
    part_index: int = 0,
    total_parts: int = 1,
    mtproto: dict[str, Any] | None = None,
    on_session_updated: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> int:
    p = Path(audio_path)
    file_size = p.stat().st_size if p.exists() else 0
    size_mb = file_size / (1024 * 1024)
    part_label = f" ({part_index + 1}/{total_parts})" if total_parts > 1 else ""

    if file_size > BOT_API_SAFE_LIMIT_BYTES:
        if not mtproto or not mtproto.get("api_id") or not mtproto.get("api_hash"):
            raise RuntimeError(
                f"Размер аудио ({size_mb:.1f} МБ) превышает лимит Bot API (50 МБ). "
                "Укажите TELEGRAM_API_ID и TELEGRAM_API_HASH для загрузки через MTProto до 2 ГБ."
            )
        if on_progress:
            on_progress(f"Отправка через MTProto{part_label}: 0% (0.0 / {size_mb:.1f} МБ)...")
        started = time.monotonic()
        last_report = [0.0]

        def _mt_progress(uploaded: int, total: int) -> None:
            now = time.monotonic()
            if uploaded < total and now - last_report[0] < 0.7:
                return
            last_report[0] = now
            if on_progress:
                pct = min(99, round((uploaded / total) * 100)) if total > 0 else 0
                sent_mb = uploaded / (1024 * 1024)
                total_mb = total / (1024 * 1024)
                elapsed = max(0.5, now - started)
                spd = sent_mb / elapsed
                spd_str = f" · {spd:.1f} МБ/с" if spd >= 0.1 else ""
                msg = (
                    f"Финализация аудио в Telegram через MTProto{part_label} ({total_mb:.1f} МБ)..."
                    if pct >= 99
                    else f"Отправка через MTProto{part_label}: {pct}% ({sent_mb:.1f} / {total_mb:.1f} МБ{spd_str})"
                )
                on_progress(msg)

        return send_audio_via_mtproto(
            api_id=int(mtproto["api_id"]),
            api_hash=str(mtproto["api_hash"]),
            bot_token=token,
            session_string=str(mtproto.get("session_string") or ""),
            channel_id=channel_id,
            audio_path=audio_path,
            thumb_path=thumb_path,
            title=title,
            performer=performer,
            duration_seconds=duration_seconds,
            caption_html=caption,
            reply_to_message_id=reply_to_id,
            on_session_updated=on_session_updated,
            on_progress=_mt_progress,
        )

    mime = "audio/mp4" if audio_path.endswith(".m4a") else "audio/mpeg"
    fields: dict[str, str] = {
        "chat_id": channel_id,
        "title": title,
        "performer": performer,
        "duration": str(int(duration_seconds)),
        "parse_mode": "HTML",
    }
    if caption:
        fields["caption"] = caption[:1024]
    if reply_to_id:
        fields["reply_to_message_id"] = str(reply_to_id)

    files: dict[str, tuple[str, str, str]] = {"audio": (p.name, audio_path, mime)}
    if thumb_path and Path(thumb_path).exists():
        files["thumbnail"] = ("thumb.jpg", thumb_path, "image/jpeg")

    if on_progress:
        on_progress(f"Отправка аудио в Telegram{part_label} ({size_mb:.1f} МБ)...")

    res = telegram_multipart_upload(token, "sendAudio", fields, files)
    return int(res["message_id"])


def publish_to_telegram(
    *,
    token: str,
    channel_id: str,
    details: TracklistDetails,
    audio_paths: list[str],
    cover_hq_path: str | None,
    thumb_path: str | None,
    duration_seconds: int,
    publish_mode: str,
    settings: AppSettings,
    mtproto: dict[str, Any] | None = None,
    on_session_updated: Callable[[str], None] | None = None,
    forward_resolver: Callable[[str, int], tuple[int, int] | None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    header_html, tracklist_html, full_caption_html = build_telegram_post_texts(
        url=details.url,
        date=details.date,
        genres=details.genres,
        tracks=details.tracks,
        settings=settings,
    )

    numeric_channel_id = channel_id
    linked_chat_id: str | None = None
    try:
        chat_info = telegram_request(token, "getChat", {"chat_id": channel_id})
        numeric_channel_id = str(chat_info["id"])
        if chat_info.get("linked_chat_id"):
            linked_chat_id = str(chat_info["linked_chat_id"])
    except Exception:
        pass

    primary_message_id = 0
    photo_message_id: int | None = None
    audio_message_id: int | None = None
    tracklist_target: TelegramTracklistTarget | None = None

    def wait_for_forward(anchor_id: int) -> tuple[int, int] | None:
        if forward_resolver is not None:
            return forward_resolver(numeric_channel_id, anchor_id)
        return None

    if publish_mode == "photo_then_audio" and cover_hq_path and Path(cover_hq_path).exists():
        if on_progress:
            on_progress("Отправка обложки в Telegram...")
        photo_fields = {"chat_id": channel_id, "parse_mode": "HTML"}
        if header_html:
            photo_fields["caption"] = header_html[:1024]
        photo_res = telegram_multipart_upload(
            token,
            "sendPhoto",
            photo_fields,
            {"photo": ("cover.jpg", cover_hq_path, "image/jpeg")},
        )
        primary_message_id = int(photo_res["message_id"])
        photo_message_id = primary_message_id

        has_tc = has_tracklist_timecodes(details.tracks)
        can_put_caption = has_tc and bool(tracklist_html) and len(tracklist_html) <= 1024

        first_audio_msg_id = 0
        for idx, ap in enumerate(audio_paths):
            part_title = (
                f"{details.set_title} (Part {idx + 1}/{len(audio_paths)})"
                if len(audio_paths) > 1
                else details.set_title
            )
            audio_cap = tracklist_html if (idx == 0 and can_put_caption) else ""
            msg_id = _send_single_audio(
                token=token,
                channel_id=channel_id,
                audio_path=ap,
                thumb_path=thumb_path,
                title=part_title,
                performer=details.performer,
                duration_seconds=duration_seconds,
                caption=audio_cap,
                part_index=idx,
                total_parts=len(audio_paths),
                mtproto=mtproto,
                on_session_updated=on_session_updated,
                on_progress=on_progress,
            )
            if idx == 0:
                first_audio_msg_id = msg_id
        if first_audio_msg_id:
            audio_message_id = first_audio_msg_id

        if can_put_caption and first_audio_msg_id:
            tracklist_target = TelegramTracklistTarget(
                chat_id=numeric_channel_id,
                placement="audio_caption",
                message_ids=[first_audio_msg_id],
            )

        comment_anchor_id = first_audio_msg_id or photo_message_id or 0
        if tracklist_html and comment_anchor_id and not can_put_caption:
            if on_progress:
                on_progress(
                    "Публикация треклиста с таймкодами в комментариях..."
                    if has_tc
                    else "Публикация треклиста в комментариях..."
                )
            commented = False
            if linked_chat_id:
                forwarded = wait_for_forward(comment_anchor_id)
                if forwarded:
                    d_chat, d_msg = forwarded
                    try:
                        sent_ids: list[int] = []
                        for chunk in split_telegram_chunks(tracklist_html):
                            sent = telegram_request(
                                token,
                                "sendMessage",
                                {
                                    "chat_id": d_chat,
                                    "text": chunk,
                                    "parse_mode": "HTML",
                                    "reply_to_message_id": d_msg,
                                    "disable_web_page_preview": True,
                                },
                            )
                            sent_ids.append(int(sent["message_id"]))
                        commented = True
                        tracklist_target = TelegramTracklistTarget(
                            chat_id=str(d_chat),
                            placement="messages",
                            message_ids=sent_ids,
                            reply_to_message_id=d_msg,
                        )
                    except Exception as exc:
                        print(f"[telegram] Не удалось отправить комментарий ({d_chat}): {exc}")
                        commented = False

            if not commented and first_audio_msg_id:
                fb_cap = (
                    tracklist_html
                    if len(tracklist_html) <= 1024
                    else compact_tracks_text(tracklist_html, 1010)[0]
                )
                if len(fb_cap) <= 1024:
                    try:
                        telegram_request(
                            token,
                            "editMessageCaption",
                            {
                                "chat_id": numeric_channel_id,
                                "message_id": first_audio_msg_id,
                                "caption": fb_cap,
                                "parse_mode": "HTML",
                            },
                        )
                        tracklist_target = TelegramTracklistTarget(
                            chat_id=numeric_channel_id,
                            placement="audio_caption",
                            message_ids=[first_audio_msg_id],
                        )
                    except Exception:
                        pass

    elif publish_mode == "audio_with_tracklist":
        fits_caption = len(full_caption_html) <= 1024
        first_audio_msg_id = 0
        for idx, ap in enumerate(audio_paths):
            part_title = (
                f"{details.set_title} (Part {idx + 1}/{len(audio_paths)})"
                if len(audio_paths) > 1
                else details.set_title
            )
            cap = (full_caption_html if fits_caption else header_html) if idx == 0 else part_title
            msg_id = _send_single_audio(
                token=token,
                channel_id=channel_id,
                audio_path=ap,
                thumb_path=thumb_path,
                title=part_title,
                performer=details.performer,
                duration_seconds=duration_seconds,
                caption=cap,
                part_index=idx,
                total_parts=len(audio_paths),
                mtproto=mtproto,
                on_session_updated=on_session_updated,
                on_progress=on_progress,
            )
            if idx == 0:
                primary_message_id = msg_id
                first_audio_msg_id = msg_id
        if first_audio_msg_id:
            audio_message_id = first_audio_msg_id
            if fits_caption:
                tracklist_target = TelegramTracklistTarget(
                    chat_id=numeric_channel_id,
                    placement="audio_caption",
                    message_ids=[first_audio_msg_id],
                )

        if not fits_caption and tracklist_html and first_audio_msg_id:
            commented = False
            if linked_chat_id:
                forwarded = wait_for_forward(first_audio_msg_id)
                if forwarded:
                    d_chat, d_msg = forwarded
                    try:
                        sent_ids = []
                        for chunk in split_telegram_chunks(tracklist_html):
                            sent = telegram_request(
                                token,
                                "sendMessage",
                                {
                                    "chat_id": d_chat,
                                    "text": chunk,
                                    "parse_mode": "HTML",
                                    "reply_to_message_id": d_msg,
                                    "disable_web_page_preview": True,
                                },
                            )
                            sent_ids.append(int(sent["message_id"]))
                        commented = True
                        tracklist_target = TelegramTracklistTarget(
                            chat_id=str(d_chat),
                            placement="messages",
                            message_ids=sent_ids,
                            reply_to_message_id=d_msg,
                        )
                    except Exception:
                        commented = False
            if not commented:
                sent_ids = []
                for chunk in split_telegram_chunks(tracklist_html):
                    sent = telegram_request(
                        token,
                        "sendMessage",
                        {
                            "chat_id": channel_id,
                            "text": chunk,
                            "parse_mode": "HTML",
                            "reply_to_message_id": first_audio_msg_id,
                            "disable_web_page_preview": True,
                        },
                    )
                    sent_ids.append(int(sent["message_id"]))
                tracklist_target = TelegramTracklistTarget(
                    chat_id=numeric_channel_id,
                    placement="messages",
                    message_ids=sent_ids,
                    reply_to_message_id=first_audio_msg_id,
                )

    else:
        for idx, ap in enumerate(audio_paths):
            part_title = (
                f"{details.set_title} (Part {idx + 1}/{len(audio_paths)})"
                if len(audio_paths) > 1
                else details.set_title
            )
            msg_id = _send_single_audio(
                token=token,
                channel_id=channel_id,
                audio_path=ap,
                thumb_path=thumb_path,
                title=part_title,
                performer=details.performer,
                duration_seconds=duration_seconds,
                caption=full_caption_html[:1024] if idx == 0 else part_title,
                part_index=idx,
                total_parts=len(audio_paths),
                mtproto=mtproto,
                on_session_updated=on_session_updated,
                on_progress=on_progress,
            )
            if idx == 0:
                primary_message_id = msg_id
                audio_message_id = msg_id
                tracklist_target = TelegramTracklistTarget(
                    chat_id=numeric_channel_id,
                    placement="audio_caption",
                    message_ids=[msg_id],
                )

    if not primary_message_id and not audio_paths:
        if on_progress:
            on_progress("Публикация релиза в Telegram (без аудио)...")
        text_to_post = header_html if linked_chat_id else full_caption_html
        chunks = split_telegram_chunks(text_to_post or header_html or details.title)
        for idx, chunk in enumerate(chunks):
            sent = telegram_request(
                token,
                "sendMessage",
                {
                    "chat_id": channel_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if idx == 0:
                primary_message_id = int(sent["message_id"])

        if linked_chat_id and tracklist_html and primary_message_id:
            forwarded = wait_for_forward(primary_message_id)
            if forwarded:
                d_chat, d_msg = forwarded
                try:
                    sent_ids = []
                    for chunk in split_telegram_chunks(tracklist_html):
                        sent = telegram_request(
                            token,
                            "sendMessage",
                            {
                                "chat_id": d_chat,
                                "text": chunk,
                                "parse_mode": "HTML",
                                "reply_to_message_id": d_msg,
                                "disable_web_page_preview": True,
                            },
                        )
                        sent_ids.append(int(sent["message_id"]))
                    tracklist_target = TelegramTracklistTarget(
                        chat_id=str(d_chat),
                        placement="messages",
                        message_ids=sent_ids,
                        reply_to_message_id=d_msg,
                    )
                except Exception:
                    pass

    if not primary_message_id:
        raise RuntimeError("Не удалось отправить ни одного сообщения в Telegram-канал.")

    message_url = f"https://t.me/{channel_id[1:]}/{primary_message_id}" if channel_id.startswith("@") else None
    return {
        "messageId": primary_message_id,
        "messageUrl": message_url,
        "channelId": numeric_channel_id,
        "photoMessageId": photo_message_id,
        "audioMessageId": audio_message_id,
        "tracklistTarget": tracklist_target,
    }


def attach_audio_to_published_post(
    *,
    token: str,
    channel_id: str,
    record: PublishedRecord,
    details: TracklistDetails,
    audio_paths: list[str],
    thumb_path: str | None,
    duration_seconds: int,
    settings: AppSettings,
    mtproto: dict[str, Any] | None = None,
    on_session_updated: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    target_channel = record.telegram_channel_id or channel_id
    if not audio_paths:
        return {
            "channelId": target_channel,
            "audioMessageId": record.telegram_audio_message_id,
            "tracklistTarget": record.telegram_tracklist_target,
        }

    _, tracklist_html, full_caption_html = build_telegram_post_texts(
        url=details.url,
        date=details.date,
        genres=details.genres,
        tracks=details.tracks,
        settings=settings,
    )
    has_tc = has_tracklist_timecodes(details.tracks)
    final_tracklist = tracklist_html
    use_caption = has_tc and bool(final_tracklist) and len(final_tracklist) <= 1024
    if has_tc and final_tracklist and len(final_tracklist) > 1024:
        compacted, _ = compact_tracks_text(final_tracklist, 1010)
        if len(compacted) <= 1024:
            final_tracklist = compacted
            use_caption = True

    first_audio_msg_id = 0
    for idx, ap in enumerate(audio_paths):
        part_title = (
            f"{details.set_title} (Part {idx + 1}/{len(audio_paths)})"
            if len(audio_paths) > 1
            else details.set_title
        )
        if idx == 0:
            cap = (
                final_tracklist
                if use_caption
                else ("" if record.publish_mode == "photo_then_audio" else full_caption_html[:1024])
            )
        else:
            cap = part_title
        reply_id = record.telegram_photo_message_id if idx == 0 else None
        msg_id = _send_single_audio(
            token=token,
            channel_id=target_channel,
            audio_path=ap,
            thumb_path=thumb_path,
            title=part_title,
            performer=details.performer,
            duration_seconds=duration_seconds,
            caption=cap,
            reply_to_id=reply_id,
            part_index=idx,
            total_parts=len(audio_paths),
            mtproto=mtproto,
            on_session_updated=on_session_updated,
        )
        if idx == 0:
            first_audio_msg_id = msg_id

    next_target = record.telegram_tracklist_target
    if use_caption and first_audio_msg_id:
        if (
            record.telegram_tracklist_target
            and record.telegram_tracklist_target.placement == "messages"
            and record.telegram_tracklist_target.message_ids
        ):
            for old_id in record.telegram_tracklist_target.message_ids:
                try:
                    telegram_request(
                        token,
                        "deleteMessage",
                        {"chat_id": record.telegram_tracklist_target.chat_id, "message_id": old_id},
                    )
                except Exception:
                    pass
        next_target = TelegramTracklistTarget(
            chat_id=target_channel,
            placement="audio_caption",
            message_ids=[first_audio_msg_id],
        )

    return {
        "channelId": target_channel,
        "audioMessageId": first_audio_msg_id or record.telegram_audio_message_id,
        "tracklistTarget": next_target,
    }


def _safe_edit_caption(token: str, chat_id: str, msg_id: int, caption: str) -> None:
    try:
        telegram_request(
            token,
            "editMessageCaption",
            {
                "chat_id": chat_id,
                "message_id": msg_id,
                "caption": caption[:1024],
                "parse_mode": "HTML",
            },
        )
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def _safe_edit_text(token: str, chat_id: str, msg_id: int, text: str) -> bool:
    try:
        telegram_request(
            token,
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": msg_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        return True
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return False
        raise


def update_published_telegram_post(
    *,
    token: str,
    channel_id: str,
    record: PublishedRecord,
    tracklist_html: str,
    full_caption_html: str,
    target_placement: str | None = None,
) -> dict[str, Any]:
    numeric_channel_id = record.telegram_channel_id or channel_id
    linked_chat_id: str | None = None
    try:
        info = telegram_request(token, "getChat", {"chat_id": channel_id})
        numeric_channel_id = str(info["id"])
        if info.get("linked_chat_id"):
            linked_chat_id = str(info["linked_chat_id"])
    except Exception:
        pass

    audio_msg_id = record.telegram_audio_message_id
    target = record.telegram_tracklist_target
    if not target:
        if target_placement == "audio_caption" and audio_msg_id:
            target = TelegramTracklistTarget(
                chat_id=numeric_channel_id, placement="audio_caption", message_ids=[audio_msg_id]
            )
        elif target_placement == "messages" and linked_chat_id:
            target = TelegramTracklistTarget(chat_id=linked_chat_id, placement="messages", message_ids=[])
        else:
            raise RuntimeError("Не сохранён ID сообщения с треклистом для обновления.")

    desired = target_placement or target.placement
    if desired == "audio_caption":
        target_audio_id = audio_msg_id or (target.message_ids[0] if target.message_ids else None) or record.telegram_message_id
        if not target_audio_id:
            raise RuntimeError("Не найден ID аудиосообщения для аннотации.")
        cap = tracklist_html if record.publish_mode == "photo_then_audio" else full_caption_html
        if len(cap) > 1024:
            cap, _ = compact_tracks_text(cap, 1010)
        if target.placement == "messages" and target.message_ids:
            for old_id in target.message_ids:
                try:
                    telegram_request(token, "deleteMessage", {"chat_id": target.chat_id, "message_id": old_id})
                except Exception:
                    pass
        _safe_edit_caption(token, numeric_channel_id, target_audio_id, cap)
        new_target = TelegramTracklistTarget(
            chat_id=numeric_channel_id, placement="audio_caption", message_ids=[target_audio_id]
        )
        return {
            "channelId": numeric_channel_id,
            "photoMessageId": record.telegram_photo_message_id,
            "audioMessageId": target_audio_id,
            "tracklistTarget": new_target,
        }

    # messages placement
    reply_chat = (
        target.chat_id
        if (target.placement == "messages" and target.chat_id != numeric_channel_id)
        else (linked_chat_id or target.chat_id or numeric_channel_id)
    )
    chunks = split_telegram_chunks(tracklist_html)
    old_ids = target.message_ids if target.placement == "messages" else []
    new_ids: list[int] = []
    for idx, chunk in enumerate(chunks):
        if idx < len(old_ids):
            try:
                _safe_edit_text(token, reply_chat, old_ids[idx], chunk)
                new_ids.append(old_ids[idx])
                continue
            except Exception:
                pass
        payload: dict[str, Any] = {
            "chat_id": reply_chat,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if target.reply_to_message_id:
            payload["reply_to_message_id"] = target.reply_to_message_id
        sent = telegram_request(token, "sendMessage", payload)
        new_ids.append(int(sent["message_id"]))

    return {
        "channelId": numeric_channel_id,
        "photoMessageId": record.telegram_photo_message_id,
        "audioMessageId": audio_msg_id,
        "tracklistTarget": TelegramTracklistTarget(
            chat_id=reply_chat,
            placement="messages",
            message_ids=new_ids,
            reply_to_message_id=target.reply_to_message_id,
        ),
    }
