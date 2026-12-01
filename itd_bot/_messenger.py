"""Messenger endpoints and request payloads."""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Mapping
from typing import Any, cast

from ._status_gate import _StatusGates
from ._transport import _id, _Transport
from .actions import ChatAction, _action_body
from .errors import MessageValidationError, ProtocolError
from .formatting import utf16_length
from .schemas import (
    ChatPayload,
    ChatsResponse,
    FileLinksResponse,
    MessagesResponse,
    ReactionsResponse,
    SendResponse,
)


def _validate_message_limits(text: str, entities: list[Any] | None) -> None:
    if utf16_length(text) > 4096:
        raise MessageValidationError(
            "Текст превышает лимит клиента сайта: 4096 единиц UTF-16."
        )
    if entities is not None:
        if len(entities) > 50:
            raise MessageValidationError(
                "Количество сущностей превышает лимит клиента сайта: 50."
            )
        if any(
            isinstance(item, dict) and item.get("type") == "sticker"
            for item in entities
        ):
            raise MessageValidationError(
                "Клиент сайта запрещает отправку стикеров; "
                "см. https://github.com/itd-social/CHATBOT-SDK/issues/17."
            )


def _uuid7() -> str:
    timestamp = time.time_ns() // 1_000_000
    if not 0 <= timestamp < 1 << 48:
        raise ValueError("System time cannot be represented as UUIDv7")
    random = secrets.randbits(74)
    value = (
        timestamp << 80
        | 7 << 76
        | (random >> 62) << 64
        | 2 << 62
        | (random & ((1 << 62) - 1))
    )
    return str(uuid.UUID(int=value))


def _send_body(
    body: dict[str, Any],
    attachments: list[Any] | None,
    entities: list[Any] | None,
    client_message_id: str | None,
) -> dict[str, Any]:
    """Add send fields and generate an ID only when none was supplied."""
    if attachments:
        body["attachments"] = attachments
    if entities:
        body["entities"] = entities
    if client_message_id is None:
        body["client_message_id"] = _uuid7()
    elif client_message_id:
        body["client_message_id"] = client_message_id
    return body


class _MessengerAPI:
    _transport: _Transport
    _status_gates: _StatusGates

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        return self._transport.request(method, path, params=params, json=json)

    def api_request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        files: Any = None,
        headers: Mapping[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        """Call an API path on the configured origin, including experimental endpoints."""
        return self._transport.api_request(
            method,
            path,
            params=params,
            json=json,
            content=content,
            files=files,
            headers=headers,
            raw=raw,
        )

    def get_follow_status(self, user_ids: list[str]) -> dict[str, Any]:
        """Return whether this account follows each user ID."""
        if not user_ids:
            return {}
        for user_id in user_ids:
            _id(user_id)
        result = self.api_request(
            "POST", "/api/users/follow-status", json={"userIds": user_ids}
        )
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ProtocolError("Invalid follow status response")
        return cast(dict[str, Any], result["data"])

    def get_chats(
        self, *, limit: int | None = None, before: str | None = None
    ) -> ChatsResponse:
        return cast(
            ChatsResponse,
            self.request(
                "GET",
                "/chats",
                params={
                    k: v
                    for k, v in {
                        "limit": limit,
                        "before": before,
                        "manual_unread": 1,
                    }.items()
                    if v is not None
                },
            ),
        )

    def get_unread_count(self) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self.request("GET", "/chats/unread", params={"manual_unread": 1}),
        )

    def get_chat(self, chat_id: str) -> ChatPayload:
        return cast(
            ChatPayload,
            self.request("GET", f"/chats/{_id(chat_id)}", params={"manual_unread": 1}),
        )

    def create_direct_chat(self, user_id: str) -> ChatPayload:
        return cast(
            ChatPayload,
            self.request("POST", "/chats/dm", json={"target_user_id": user_id}),
        )

    def get_messages(
        self, chat_id: str, *, limit: int | None = None, before: str | None = None
    ) -> MessagesResponse:
        return cast(
            MessagesResponse,
            self.request(
                "GET",
                f"/chats/{_id(chat_id)}/messages",
                params={
                    k: v
                    for k, v in {"limit": limit, "before": before}.items()
                    if v is not None
                },
            ),
        )

    def get_messages_around(
        self, chat_id: str, message_id: str, *, limit: int = 40
    ) -> MessagesResponse:
        return cast(
            MessagesResponse,
            self.request(
                "GET",
                f"/chats/{_id(chat_id)}/messages/around/{_id(message_id)}",
                params={"limit": limit},
            ),
        )

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to_id: str | None = None,
        attachments: list[Any] | None = None,
        entities: list[Any] | None = None,
        client_message_id: str | None = None,
        validate_limits: bool = False,
    ) -> SendResponse:
        """Send raw text/entities, optionally checking the web-client limits.

        With validate_limits=True, reject text over 4096 UTF-16 code units,
        more than 50 entities or sticker entities with MessageValidationError
        before HTTP. These are client limits, not a server guarantee.
        """
        if validate_limits:
            _validate_message_limits(text, entities)
        body = _send_body(
            {"text": text, "reply_to_id": reply_to_id},
            attachments,
            entities,
            client_message_id,
        )
        path = f"/chats/{_id(chat_id)}/messages"
        with self._status_gates.message(chat_id):
            return cast(SendResponse, self.request("POST", path, json=body))

    def send_message_to_user(
        self,
        user_id: str,
        text: str,
        *,
        attachments: list[Any] | None = None,
        entities: list[Any] | None = None,
        client_message_id: str | None = None,
        validate_limits: bool = False,
    ) -> SendResponse:
        """Send to a user; validate_limits has the same rules as send_message."""
        if validate_limits:
            _validate_message_limits(text, entities)
        body = _send_body({"text": text}, attachments, entities, client_message_id)
        return cast(
            SendResponse,
            self.request("POST", f"/users/{_id(user_id)}/messages", json=body),
        )

    def send_formatted(self, chat_id: str, content: Any, **kwargs: Any) -> SendResponse:
        from .formatting import Text

        if not isinstance(content, Text):
            raise TypeError("content must be a Text builder")
        text, entities = content.build()
        return self.send_message(chat_id, text, entities=entities, **kwargs)

    def send_formatted_to_user(
        self, user_id: str, content: Any, **kwargs: Any
    ) -> SendResponse:
        from .formatting import Text

        if not isinstance(content, Text):
            raise TypeError("content must be a Text builder")
        text, entities = content.build()
        return self.send_message_to_user(user_id, text, entities=entities, **kwargs)

    def edit_message(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        attachments: list[Any] | None = None,
        entities: list[Any] | None = None,
        validate_limits: bool = False,
    ) -> dict[str, Any]:
        """Edit a message.

        ``entities`` is sent whenever it is not None, so an empty list goes to
        the server as ``[]``. ``send_message`` skips empty entities instead.
        The SDK keeps the difference on purpose: an empty list may clear the
        formatting on edit. Not verified on the live ITD.
        validate_limits=True applies the same client limits as send_message
        before HTTP; the default keeps the raw request unchanged.
        """
        if validate_limits:
            _validate_message_limits(text, entities)
        body: dict[str, Any] = {"text": text}
        if attachments:
            body["attachments"] = attachments
        if entities is not None:
            body["entities"] = entities
        return cast(
            dict[str, Any],
            self.request(
                "PATCH", f"/chats/{_id(chat_id)}/messages/{_id(message_id)}", json=body
            ),
        )

    def delete_messages(
        self, chat_id: str, message_ids: list[str], *, for_everyone: bool = False
    ) -> Any:
        scope = "all" if for_everyone else "me"
        return self.request(
            "POST",
            f"/chats/{_id(chat_id)}/messages/delete-for-{scope}",
            json={"message_ids": message_ids},
        )

    def forward_messages(
        self,
        chat_id: str,
        source_chat_id: str,
        message_ids: list[str],
        *,
        client_message_ids: list[str] | dict[str, str] | None = None,
    ) -> Any:
        """Forward messages with optional caller-supplied client IDs.

        Accept a mapping from source message IDs to client IDs, or a legacy list
        in message_ids order. Lists of matching length are converted to mappings.
        Mismatched lists are passed through for server validation, as before.
        None and empty containers are omitted. A live check accepted a mapping
        and rejected a raw list; these IDs still do not guarantee idempotency.
        Network failures are not retried.
        """
        body: dict[str, Any] = {
            "source_chat_id": source_chat_id,
            "message_ids": message_ids,
        }
        if isinstance(client_message_ids, list) and len(client_message_ids) == len(
            message_ids
        ):
            client_message_ids = dict(zip(message_ids, client_message_ids, strict=True))
        if client_message_ids:
            body["client_message_ids"] = client_message_ids
        path = f"/chats/{_id(chat_id)}/messages/forward"
        with self._status_gates.message(chat_id):
            return self.request("POST", path, json=body)

    def mark_read(self, chat_id: str, message_id: str) -> Any:
        return self.request(
            "POST",
            f"/chats/{_id(chat_id)}/read",
            json={"last_read_message": message_id},
        )

    def mark_unread(self, chat_id: str, unread: bool = True) -> Any:
        return self.request(
            "PATCH", f"/chats/{_id(chat_id)}/unread", json={"unread": unread}
        )

    def accept_chat(self, chat_id: str) -> Any:
        return self.request("POST", f"/chats/{_id(chat_id)}/accept")

    def set_pinned(self, chat_id: str, pinned: bool) -> Any:
        return self.request(
            "PATCH", f"/chats/{_id(chat_id)}/pin", json={"is_pinned": pinned}
        )

    def set_muted(self, chat_id: str, muted: bool) -> Any:
        return self.request(
            "PATCH", f"/chats/{_id(chat_id)}/mute", json={"is_muted": muted}
        )

    def send_action(
        self,
        chat_id: str,
        action: ChatAction | str = ChatAction.TYPING,
        *,
        progress: float | None = None,
    ) -> Any:
        """Send a chat action status.

        ``action`` is a :class:`ChatAction` or any non-empty string (the server
        decides the result for unknown ones). ``progress`` is only allowed for
        ``upload_*`` actions and must be a number from 0 to 1 inclusive; invalid
        values raise ``ValueError`` before any request is made.
        """
        body = _action_body(action, progress)
        return self.request("POST", f"/chats/{_id(chat_id)}/action", json=body)

    def clear_history(self, chat_id: str, *, for_everyone: bool = False) -> Any:
        return self.request(
            "POST",
            f"/chats/{_id(chat_id)}/clear-history" + ("-all" if for_everyone else ""),
        )

    def delete_chat(self, chat_id: str, *, for_everyone: bool = False) -> Any:
        return self.request(
            "POST", f"/chats/{_id(chat_id)}/delete", json={"for_everyone": for_everyone}
        )

    def get_reaction_catalog(self) -> Any:
        return self.request("GET", "/reactions/available")

    def get_reactions(self, chat_id: str, message_id: str) -> ReactionsResponse:
        return cast(
            ReactionsResponse,
            self.request(
                "GET", f"/chats/{_id(chat_id)}/messages/{_id(message_id)}/reactions"
            ),
        )

    def set_reactions(
        self,
        chat_id: str,
        message_id: str,
        reactions: list[Any],
        *,
        expected_version: str,
        operation_id: str,
    ) -> Any:
        return self.request(
            "PUT",
            f"/chats/{_id(chat_id)}/messages/{_id(message_id)}/reactions",
            json={
                "reactions": reactions,
                "expected_version": expected_version,
                "operation_id": operation_id,
            },
        )

    def add_reaction(self, chat_id: str, message_id: str, emoji: str) -> Any:
        """Add an emoji while preserving the account's existing selected reactions."""
        return self._update_reactions(chat_id, message_id, emoji, add=True)

    def remove_reaction(self, chat_id: str, message_id: str, emoji: str) -> Any:
        """Remove an emoji while preserving the account's other reactions."""
        return self._update_reactions(chat_id, message_id, emoji, add=False)

    def _update_reactions(
        self, chat_id: str, message_id: str, emoji: str, *, add: bool
    ) -> Any:
        if not isinstance(emoji, str) or not emoji:
            raise ValueError("emoji must be a non-empty string")
        current = self.get_reactions(chat_id, message_id)
        if (
            not isinstance(current, dict)
            or not isinstance(current.get("reaction_version"), str)
            or not isinstance(current.get("reactions"), list)
        ):
            raise ProtocolError("Invalid reactions response")
        selected: list[Any] = []
        for item in current["reactions"]:
            if not isinstance(item, dict) or not isinstance(item.get("reaction"), dict):
                raise ProtocolError("Invalid reaction entry")
            if item.get("chosen") is True:
                selected.append(item["reaction"])
        reaction = {"type": "emoji", "emoji": emoji}
        if add:
            if reaction not in selected:
                selected.append(reaction)
        else:
            selected = [item for item in selected if item != reaction]
        return self.set_reactions(
            chat_id,
            message_id,
            selected,
            expected_version=current["reaction_version"],
            operation_id=str(uuid.uuid4()),
        )

    def get_presence(self, user_id: str) -> Any:
        return self.request("GET", f"/presence/{_id(user_id)}")

    def get_presence_many(self, user_ids: list[str]) -> Any:
        return self.request("POST", "/presence", json={"user_ids": user_ids})

    def mark_voice_heard(self, chat_id: str, message_id: str) -> Any:
        return self.request(
            "POST", f"/chats/{_id(chat_id)}/messages/{_id(message_id)}/heard"
        )

    def get_heard_messages(self, chat_id: str, message_ids: list[str]) -> Any:
        return self.request(
            "POST", f"/chats/{_id(chat_id)}/heard", json={"message_ids": message_ids}
        )

    def get_media(
        self,
        chat_id: str,
        category: str,
        *,
        before: str | None = None,
        limit: int | None = None,
    ) -> Any:
        return self.request(
            "GET",
            f"/chats/{_id(chat_id)}/media",
            params={
                k: v
                for k, v in {
                    "category": category,
                    "before": before,
                    "limit": limit,
                }.items()
                if v is not None
            },
        )

    def get_file_links(self, chat_id: str, file_ids: list[str]) -> FileLinksResponse:
        return cast(
            FileLinksResponse,
            self.request(
                "POST", f"/chats/{_id(chat_id)}/file-links", json={"file_ids": file_ids}
            ),
        )
