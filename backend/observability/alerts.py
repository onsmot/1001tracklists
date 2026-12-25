"""Loopback-only Grafana Alerting webhook forwarding alerts to Telegram admin chats."""

from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING, Any

from backend.core import env_str, inc_alerts_delivery_failed
from backend.modules.delivery import notify_telegram_chat

if TYPE_CHECKING:
    from backend.api import SetCastServerState

logger = logging.getLogger("alerts")


def format_grafana_alert_telegram_html(payload: dict[str, Any]) -> str:
    """Render a Grafana Unified Alerting webhook payload into clean Telegram HTML."""
    alerts = payload.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        status = str(payload.get("status") or "firing").lower()
        title = str(payload.get("title") or "SetCast Alert").strip()
        icon = "✅" if status == "resolved" else "🔴"
        return f"{icon} <b>{html.escape(title)}</b>"

    blocks: list[str] = []
    valid_alerts = [item for item in alerts if isinstance(item, dict)]
    for item in valid_alerts[:6]:
        item_status = str(
            item.get("status") or payload.get("status") or "firing"
        ).lower()
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        annotations = (
            item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
        )
        name = str(
            labels.get("alertname") or payload.get("title") or "SetCast Alert"
        ).strip()
        summary = str(
            annotations.get("summary") or annotations.get("description") or ""
        ).strip()
        icon = "✅ Восстановлено" if item_status == "resolved" else "🔴 Тревога"
        line = f"<b>{icon}: {html.escape(name)}</b>"
        if summary:
            line += f"\n{html.escape(summary)}"
        blocks.append(line)

    if not blocks:
        return "🔴 <b>SetCast Alert</b>"
    extra = len(valid_alerts) - 6
    if extra > 0:
        blocks.append(f"<i>…и ещё {extra} алерт(ов)</i>")
    return "\n\n".join(blocks)


def handle_grafana_alert(
    state: SetCastServerState, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Forward a Grafana alert webhook to configured ``TELEGRAM_ADMIN_CHAT_ID`` recipients."""
    token, _ = state.store.get_telegram_credentials()
    raw_chats = (state.admin_chat_id or env_str("TELEGRAM_ADMIN_CHAT_ID")).strip()
    chat_ids = [c.strip() for c in raw_chats.split(",") if c.strip()]

    if not token or not chat_ids:
        logger.warning(
            "Grafana alert received, but TELEGRAM_BOT_TOKEN or TELEGRAM_ADMIN_CHAT_ID is empty."
        )
        return 200, {"ok": True, "skipped": "telegram_admin_unconfigured"}

    text_html = format_grafana_alert_telegram_html(payload)
    delivered = 0
    failed = 0
    for cid in chat_ids:
        if notify_telegram_chat(token, cid, text_html):
            delivered += 1
        else:
            failed += 1

    alert_status = str(payload.get("status") or "firing")
    if failed > 0:
        inc_alerts_delivery_failed(failed)
        logger.warning(
            "Grafana alert (%s) delivery incomplete delivered=%d failed=%d total=%d",
            alert_status,
            delivered,
            failed,
            len(chat_ids),
        )
        return 502, {"ok": False, "delivered": delivered, "failed": failed}
    logger.info(
        "Forwarded Grafana alert (%s) delivered=%d total=%d",
        alert_status,
        delivered,
        len(chat_ids),
    )
    return 200, {"ok": True, "delivered": delivered}
