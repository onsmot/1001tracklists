"""Repository for persistent tracklist cache, Telegram forward mappings, and cue points."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from backend.core import TrackItem, TracklistDetails, normalize_chat_key, utc_now_iso

from .base import BaseRepository

logger = logging.getLogger("store")


class CacheRepository(BaseRepository):
    """Stores scraped tracklist details, discussion-group forward IDs, and manual cues."""

    def save_telegram_forward(
        self,
        channel_id: str | int,
        channel_message_id: int,
        discussion_chat_id: int,
        discussion_message_id: int,
    ) -> None:
        """Record a channel-post to discussion-group forward mapping and prune entries >30d.

        Args:
            channel_id: Telegram channel ``@username`` or numeric ID.
            channel_message_id: Message ID in the broadcast channel.
            discussion_chat_id: Linked discussion group chat ID.
            discussion_message_id: Automatically forwarded message ID inside the group.
        """
        key = f"{normalize_chat_key(channel_id)}:{int(channel_message_id)}"
        now_s = int(time.time())
        cutoff = now_s - 30 * 24 * 3600
        with self.ctx.lock:
            self.ctx.conn.execute(
                """
                INSERT OR REPLACE INTO telegram_forwards
                (forward_key, discussion_chat_id, discussion_message_id, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (key, int(discussion_chat_id), int(discussion_message_id), now_s),
            )
            self.ctx.conn.execute(
                "DELETE FROM telegram_forwards WHERE created_at < ?", (cutoff,)
            )
            self.ctx.commit_if_outer()

    def get_telegram_forward(
        self, channel_id: str | int, channel_message_id: int
    ) -> tuple[int, int] | None:
        """Look up ``(discussion_chat_id, discussion_message_id)`` for a channel post.

        Args:
            channel_id: Telegram channel ``@username`` or numeric ID.
            channel_message_id: Message ID in the broadcast channel.

        Returns:
            ``(discussion_chat_id, discussion_message_id)`` or ``None`` if absent.
        """
        key = f"{normalize_chat_key(channel_id)}:{int(channel_message_id)}"
        row = self.fetch_one(
            "SELECT discussion_chat_id, discussion_message_id FROM telegram_forwards WHERE forward_key = ? LIMIT 1",
            (key,),
        )
        if not row:
            return None
        return int(row["discussion_chat_id"]), int(row["discussion_message_id"])

    def resolve_telegram_forward(
        self,
        channel_id: str | int,
        channel_message_id: int,
        timeout_s: float = 20.0,
    ) -> tuple[int, int] | None:
        """Poll SQLite briefly for an incoming Telegram automatic forward webhook.

        Polls every ``0.5s`` until the webhook handler writes the forward mapping
        or ``timeout_s`` elapses.

        Args:
            channel_id: Telegram channel ``@username`` or numeric ID.
            channel_message_id: Message ID in the broadcast channel.
            timeout_s: Maximum wait duration in seconds (default ``20.0``;
                publisher pipeline passes ``45.0``).

        Returns:
            ``(discussion_chat_id, discussion_message_id)`` or ``None`` on timeout.

        Example:
            ```python
            fwd = store.resolve_telegram_forward("-1001234567890", 42, timeout_s=45.0)
            if fwd:
                discussion_chat_id, discussion_msg_id = fwd
            ```
        """
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            found = self.get_telegram_forward(channel_id, channel_message_id)
            if found is not None:
                return found
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)

    def get_cue_points(self, tracklist_id: str) -> dict[str, Any] | None:
        """Return saved manual/Mini App cue points for ``tracklist_id``."""
        row = self.fetch_one(
            """
            SELECT tracklist_id, tracks_json, cue_status, source, audio_url, updated_at, updated_by
            FROM cue_points WHERE tracklist_id = ? LIMIT 1
            """,
            (tracklist_id,),
        )
        if not row:
            return None
        try:
            tracks = json.loads(row["tracks_json"])
        except Exception as exc:
            logger.warning(
                "Corrupt cue_points tracks_json tracklist=%s: %s", tracklist_id, exc
            )
            tracks = []
        return {
            "tracklistId": row["tracklist_id"],
            "tracks": tracks,
            "cueStatus": row["cue_status"],
            "source": row["source"],
            "audioUrl": row["audio_url"],
            "updatedAt": row["updated_at"],
            "updatedBy": row["updated_by"],
        }

    def save_cue_points(
        self,
        tracklist_id: str,
        tracks: list[TrackItem],
        cue_status: str = "manual",
        source: str = "telegram_webapp",
        audio_url: str | None = None,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        """Persist manual or Telegram Mini App cue points for ``tracklist_id``."""
        now = utc_now_iso()
        serialized = [t.to_dict() for t in tracks]
        self.execute_commit(
            """
            INSERT OR REPLACE INTO cue_points
            (tracklist_id, tracks_json, cue_status, source, audio_url, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tracklist_id,
                json.dumps(serialized, ensure_ascii=False),
                cue_status,
                source,
                audio_url,
                now,
                updated_by,
            ),
        )
        return {
            "tracklistId": tracklist_id,
            "tracks": serialized,
            "cueStatus": cue_status,
            "source": source,
            "audioUrl": audio_url,
            "updatedAt": now,
            "updatedBy": updated_by,
        }

    def list_cue_points(self, limit: int = 50) -> list[dict[str, Any]]:
        """List saved cue-point records ordered by most recently updated."""
        safe_limit = max(1, min(100, int(limit)))
        rows = self.fetch_all(
            """
            SELECT tracklist_id, tracks_json, cue_status, source, audio_url, updated_at, updated_by
            FROM cue_points
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                tracks = json.loads(row["tracks_json"])
                if not isinstance(tracks, list):
                    tracks = []
            except Exception:
                tracks = []
            out.append(
                {
                    "tracklistId": row["tracklist_id"],
                    "tracks": tracks,
                    "cueStatus": row["cue_status"],
                    "source": row["source"],
                    "audioUrl": row["audio_url"],
                    "updatedAt": row["updated_at"],
                    "updatedBy": row["updated_by"],
                }
            )
        return out

    def delete_cue_points(self, tracklist_id: str) -> None:
        """Delete saved cue points for ``tracklist_id``."""
        self.execute_commit(
            "DELETE FROM cue_points WHERE tracklist_id = ?",
            (tracklist_id,),
        )

    def save_tracklist_details(self, details: TracklistDetails) -> None:
        """Persist scraped tracklist details so retries and audio downloads skip 1001Tracklists."""
        if not details or not details.id:
            return
        self.execute_commit(
            "INSERT OR REPLACE INTO tracklist_cache (tracklist_id, url, data, fetched_at) VALUES (?, ?, ?, ?)",
            (
                details.id,
                details.url,
                json.dumps(details.to_dict(), ensure_ascii=False),
                utc_now_iso(),
            ),
        )

    def get_cached_tracklist_details(
        self, tracklist_id: str
    ) -> TracklistDetails | None:
        """Return permanently cached :class:`TracklistDetails` for ``tracklist_id``."""
        tid = (tracklist_id or "").strip()
        if not tid:
            return None
        return self.get_json_model(
            "tracklist_cache", "tracklist_id", tid, TracklistDetails.from_dict
        )
