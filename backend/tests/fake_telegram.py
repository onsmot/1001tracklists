"""Stateful in-memory fake for Telegram Bot API calls used in behavioral tests."""

from __future__ import annotations

from typing import Any


class FakeTelegram:
    """Records Telegram Bot API calls and models messages/captions in memory."""

    def __init__(
        self,
        *,
        channel_id: str = "-100123",
        linked_chat_id: str = "-100999",
    ) -> None:
        self.channel_id = channel_id
        self.linked_chat_id = linked_chat_id
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.next_message_id = 500
        self.messages: dict[tuple[str, int], dict[str, Any]] = {}
        self.fail_methods: dict[str, Exception] = {}

    def seed_message(
        self,
        chat_id: str,
        message_id: int,
        *,
        text: str = "",
        caption: str = "",
    ) -> None:
        self.messages[(str(chat_id), int(message_id))] = {
            "text": text,
            "caption": caption,
        }

    def call_names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def fetch_channel_chat_info(
        self, token: str, channel_id: str
    ) -> tuple[str, str]:
        self.calls.append(("getChat", {"chat_id": channel_id}))
        return self.channel_id, self.linked_chat_id

    def request(
        self, token: str, method: str, body: dict[str, Any], timeout_s: float = 45.0
    ) -> Any:
        self.calls.append((method, dict(body)))
        if method in self.fail_methods:
            raise self.fail_methods[method]

        chat_id = str(body.get("chat_id", ""))
        if method == "getChat":
            return {
                "id": int(self.channel_id),
                "linked_chat_id": int(self.linked_chat_id)
                if self.linked_chat_id
                else None,
            }
        if method == "editMessageCaption":
            msg_id = int(body["message_id"])
            key = (chat_id, msg_id)
            if key not in self.messages:
                raise RuntimeError("Telegram API (editMessageCaption): message not found")
            caption = str(body.get("caption", ""))
            if len(caption) > 1024:
                raise RuntimeError("Telegram API (editMessageCaption): caption too long")
            self.messages[key]["caption"] = caption
            return {"message_id": msg_id, "caption": self.messages[key]["caption"]}
        if method == "editMessageText":
            msg_id = int(body["message_id"])
            key = (chat_id, msg_id)
            if key not in self.messages:
                raise RuntimeError("Telegram API (editMessageText): message not found")
            text = str(body.get("text", ""))
            if len(text) > 4096:
                raise RuntimeError("Telegram API (editMessageText): message is too long")
            self.messages[key]["text"] = text
            return {"message_id": msg_id, "text": self.messages[key]["text"]}
        if method == "sendMessage":
            text = str(body.get("text", ""))
            if len(text) > 4096:
                raise RuntimeError("Telegram API (sendMessage): message is too long")
            msg_id = self.next_message_id
            self.next_message_id += 1
            self.messages[(chat_id, msg_id)] = {
                "text": text,
                "caption": "",
            }
            return {"message_id": msg_id, "text": self.messages[(chat_id, msg_id)]["text"]}
        if method == "deleteMessage":
            msg_id = int(body["message_id"])
            self.messages.pop((chat_id, msg_id), None)
            return True
        if method == "deleteMessages":
            for raw_id in body.get("message_ids", []):
                self.messages.pop((chat_id, int(raw_id)), None)
            return True
        raise AssertionError(f"Unexpected Telegram method in FakeTelegram: {method}")
