from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

from . import _files, _transport, _updates, _websocket
from ._transport import _id
from ._updates import _event_type as _event_type
from ._updates import _EventRunner as _EventRunner
from ._updates import _run_by_chat as _run_by_chat
from ._websocket import _WebSocketClosed as _WebSocketClosed
from .actions import ChatAction, ChatActionHandle, ProgressSource, _action_body
from .auth import RefreshSession, _claims
from .environment import _environment_options
from .errors import APIError as APIError
from .errors import MessageValidationError
from .errors import ProtocolError as ProtocolError
from .errors import RateLimitError as RateLimitError
from .errors import ResetRequired as ResetRequired
from .message_ids import _uuid7
from .polling import (
    ErrorAction,
    pause,
)
from .post import Post
from .rate_limits import RateLimiter, default_limiter
from .schemas import (
    ChatPayload,
    ChatsResponse,
    FileLinksResponse,
    MessagesResponse,
    ReactionsResponse,
    SendResponse,
    UpdateEvent,
    UpdatesResponse,
    UploadFinalizeResponse,
)
from .user import User

_log = logging.getLogger(__name__)
_NO_RETRY = "_itd_no_retry"
_WS_AUTH_RETRIES = 3


def _validate_message_limits(text: str, entities: list[Any] | None) -> None:
    # surrogatepass matches JavaScript String.length even for lone surrogates.
    if len(text.encode("utf-16-le", errors="surrogatepass")) // 2 > 4096:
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


class Bot:
    """Synchronous client for the observed ITD messenger API.

    token is a short-lived access token; refresh_token enables cookie-based refresh.
    All responses are raw JSON to preserve unknown fields.

    ``get_retries`` is how many times a GET is repeated after a network failure
    or HTTP 500/502/503/504 (``0`` turns it off). Writes and streamed downloads
    are never repeated.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = "https://xn--d1ah4a.com",
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        refresh_token: str | None = None,
        session_path: str | os.PathLike[Any] | None = ".itd-session.json",
        limiter: RateLimiter | None = None,
        get_retries: int = 2,
        on_protocol_error: str = "raise",
    ):
        if not isinstance(on_protocol_error, str) or on_protocol_error not in {
            "raise",
            "skip",
        }:
            raise ValueError("on_protocol_error must be 'raise' or 'skip'")
        self._on_protocol_error = on_protocol_error
        self._protocol_errors: deque[Any] = deque(maxlen=32)
        self._protocol_lock = threading.Lock()
        self._poll_options: dict[str, Any] = {}
        self._dispatcher_options: dict[str, Any] = {}
        if token is None and refresh_token is None:
            raise ValueError("A bearer token or refresh token is required")
        if token is not None and (not token or "\n" in token or "\r" in token):
            raise ValueError("A valid bearer token is required")
        parts = urlsplit(base_url)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.netloc
            or parts.query
            or parts.fragment
        ):
            raise ValueError("base_url must be an http(s) origin or base path")
        if isinstance(get_retries, bool) or not isinstance(get_retries, int):
            raise ValueError("get_retries must be a non-negative integer")
        if get_retries < 0:
            raise ValueError("get_retries must be a non-negative integer")
        self._get_retries = get_retries
        self._token = token
        self.base_url = base_url.rstrip("/")
        if client is None:
            limits = httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=60.0,
            )
            try:
                self._client = httpx.Client(
                    http2=True, timeout=timeout, follow_redirects=False, limits=limits
                )
            except ImportError:
                self._client = httpx.Client(
                    timeout=timeout, follow_redirects=False, limits=limits
                )
        else:
            self._client = client
        self._owns_client = client is None
        self._account_lock = threading.Lock()
        self._account_cache: tuple[str, str | None, str] | None = None
        self._fallback_account: str | None = None
        self._rate_limits = (
            limiter
            if limiter is not None
            else default_limiter(f"{parts.scheme.lower()}://{parts.netloc.lower()}")
        )
        try:
            self._refresh_session = (
                RefreshSession(
                    refresh_token,
                    client=self._client,
                    base_url=self.base_url,
                    session_path=session_path,
                    access_token=token,
                    rate_limits=self._rate_limits,
                )
                if refresh_token is not None
                else None
            )
        except Exception:
            if self._owns_client:
                self._client.close()
            raise

    @classmethod
    def from_refresh_token(cls, refresh_token: str, **kwargs: Any) -> Bot:
        return cls(refresh_token=refresh_token, **kwargs)

    @classmethod
    def from_env(cls, **kwargs: Any) -> Bot:
        """Create a Bot from ITD_* environment variables, with explicit overrides.

        No .env file is loaded. Forward ``dispatcher_options`` to Dispatcher
        and ``poll_options`` to polling explicitly; neither contains credentials.
        """
        options, polling, dispatcher = _environment_options(os.environ.copy(), kwargs)
        bot = cls(**options)
        bot._poll_options, bot._dispatcher_options = polling, dispatcher
        return bot

    @property
    def poll_options(self) -> dict[str, Any]:
        """A copy of the nonsecret workers/interval settings read by from_env."""
        return self._poll_options.copy()

    @property
    def dispatcher_options(self) -> dict[str, Any]:
        """A copy of the nonsecret read_mode setting read by from_env."""
        return self._dispatcher_options.copy()

    def _static_token(self) -> str:
        # Without a refresh session the constructor guarantees a bearer token.
        return cast(str, self._token)

    def _access_token(self) -> str:
        if self._refresh_session is not None:
            return self._refresh_session.get_access_token()
        return self._static_token()

    def _account_key(self, access_token: str) -> str:
        """Stable opaque account key for rate-limit buckets; never the token itself.

        Uses the account ID (JWT sub) the session or token carries, hashed;
        otherwise a random key unique to this instance.
        """
        session_subject = (
            self._refresh_session.subject if self._refresh_session else None
        )
        with self._account_lock:
            cached = self._account_cache
            if (
                cached is not None
                and cached[0] == access_token
                and cached[1] == session_subject
            ):
                return cached[2]
            subject = session_subject or _claims(access_token).get("sub")
            if isinstance(subject, str) and subject:
                digest = hashlib.sha256(b"itd-account:" + subject.encode("utf-8"))
                key = "sub:" + digest.hexdigest()[:24]
            else:
                if self._fallback_account is None:
                    self._fallback_account = "bot:" + uuid.uuid4().hex
                key = self._fallback_account
            self._account_cache = (access_token, session_subject, key)
            return key

    def _access_state(self) -> tuple[str, int]:
        if self._refresh_session is not None:
            return self._refresh_session.get_access_state()
        return self._static_token(), 0

    @property
    def refresh_count(self) -> int:
        return self._refresh_session.refresh_count if self._refresh_session else 0

    def __enter__(self) -> Bot:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def set_token(self, token: str) -> None:
        if not token or "\n" in token or "\r" in token:
            raise ValueError("A valid bearer token is required")
        if self._refresh_session is not None:
            self._refresh_session.set_access_token(token)
        self._token = token

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Call a relative messenger endpoint."""
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError(
                "path must be a relative messenger endpoint starting with /"
            )
        return self.api_request(
            method, "/api/v1/messenger" + path, params=params, json=json
        )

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
        return _transport.api_request(
            self,
            method,
            path,
            params=params,
            json=json,
            content=content,
            files=files,
            headers=headers,
            raw=raw,
            sleep=time.sleep,
        )

    def _api_request_once(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None,
        json: Any,
        content: bytes | None,
        files: Any,
        headers: dict[str, str],
        raw: bool,
    ) -> Any:
        return _transport._api_request_once(
            self,
            method,
            path,
            params=params,
            json=json,
            content=content,
            files=files,
            headers=headers,
            raw=raw,
        )

    def _refresh_after_401(self, rejected: str, generation: int) -> str:
        assert self._refresh_session is not None
        try:
            return self._refresh_session.refresh_after_401(rejected, generation)
        except Exception as exc:
            # Refresh is a write: its failure must not trigger a GET retry.
            setattr(exc, _NO_RETRY, True)
            raise

    def upload_file(
        self,
        source: str | os.PathLike[Any] | bytes,
        *,
        filename: str | None = None,
        mime: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> UploadFinalizeResponse:
        """Upload bytes or a local file using the messenger's multipart-by-chunk protocol."""
        return _files.upload_file(
            self,
            source,
            filename=filename,
            mime=mime,
            metadata=metadata,
            on_progress=on_progress,
            open_file=open,
        )

    def send_file(
        self,
        chat_id: str,
        source: str | os.PathLike[Any] | bytes,
        *,
        text: str = "",
        filename: str | None = None,
        mime: str | None = None,
        reply_to_id: str | None = None,
        client_message_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> SendResponse:
        return _files.send_file(
            self,
            chat_id,
            source,
            text=text,
            filename=filename,
            mime=mime,
            reply_to_id=reply_to_id,
            client_message_id=client_message_id,
            metadata=metadata,
            on_progress=on_progress,
        )

    def send_photo(
        self,
        chat_id: str,
        source: str | os.PathLike[Any] | bytes,
        *,
        caption: str = "",
        compress: bool = False,
        filename: str | None = None,
        mime: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> SendResponse:
        """Send an image, optionally preparing a JPEG like the web client."""
        return _files.send_photo(
            self,
            chat_id,
            source,
            caption=caption,
            compress=compress,
            filename=filename,
            mime=mime,
            metadata=metadata,
            **kwargs,
        )

    def send_video(
        self,
        chat_id: str,
        source: str | os.PathLike[Any] | bytes,
        *,
        caption: str = "",
        compress: bool = False,
        **kwargs: Any,
    ) -> SendResponse:
        """Send a video; optional compression requires the ffmpeg executable."""
        return _files.send_video(
            self, chat_id, source, caption=caption, compress=compress, **kwargs
        )

    def send_music(
        self,
        chat_id: str,
        source: str | os.PathLike[Any] | bytes,
        *,
        caption: str = "",
        **kwargs: Any,
    ) -> SendResponse:
        """Send an audio file without transcoding."""
        return _files.send_music(self, chat_id, source, caption=caption, **kwargs)

    def send_audio(
        self,
        chat_id: str,
        source: str | os.PathLike[Any] | bytes,
        *,
        caption: str = "",
        **kwargs: Any,
    ) -> SendResponse:
        return _files.send_audio(self, chat_id, source, caption=caption, **kwargs)

    def get_user(self, user_id_or_username: str) -> User:
        """Fetch a user profile by ID or username; optional @ is accepted."""
        if not isinstance(user_id_or_username, str):
            raise ValueError("user ID or username must be a non-empty string")
        identifier = user_id_or_username.removeprefix("@")
        return User.from_dict(
            self.api_request("GET", f"/api/users/{_id(identifier)}"), bot=self
        )

    def get_me(self) -> User:
        """Fetch the authenticated account's profile."""
        return User.from_dict(self.api_request("GET", "/api/users/me"), bot=self)

    def get_post(self, post_id: str) -> Post:
        """Fetch an accessible post by ID."""
        result = self.api_request("GET", f"/api/posts/{_id(post_id)}")
        data = result.get("data") if isinstance(result, dict) else None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id"), str)
            or not data["id"]
        ):
            raise ProtocolError("Invalid post response")
        if data["id"] != post_id:
            raise ProtocolError("Post response ID does not match request")
        return Post(id=data["id"], raw=data, _bot=self)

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

    def download_banner(self, url: str, destination: str | os.PathLike[Any]) -> Path:
        """Download a profile banner from ITD's CDN without sending authentication."""
        return _files.download_banner(
            self, url, destination, client_factory=httpx.Client
        )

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
        return cast(
            SendResponse,
            self.request("POST", f"/chats/{_id(chat_id)}/messages", json=body),
        )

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
        return self.request(
            "POST", f"/chats/{_id(chat_id)}/messages/forward", json=body
        )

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

    def chat_action(
        self,
        chat_id: str,
        action: ChatAction | str = ChatAction.TYPING,
        *,
        interval: float = 3.0,
        progress: ProgressSource = None,
    ) -> ChatActionHandle:
        """Show a chat action for the duration of a ``with`` block.

        The first request is sent in ``__enter__`` and raises as usual; a daemon
        thread then repeats it every ``interval`` seconds (at least 1.0) with the
        current ``handle.progress`` until the block exits. ``progress`` may be a
        number, None or a callable evaluated on every tick. The first background
        failure stops the loop and is kept in ``handle.error``. Requests go
        through the shared rate limiter.
        """
        return ChatActionHandle(
            self, chat_id, action, interval=interval, progress=progress
        )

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

    def create_file_session(self) -> None:
        """Create the short-lived browser file cookie in this client's cookie jar."""
        return _files.create_file_session(self)

    def download_file(
        self,
        chat_id: str,
        file_id: str,
        *,
        destination: str | os.PathLike[Any] | None = None,
    ) -> bytes | Path:
        """Resolve a chat attachment and download it; destination streams to a new file."""
        return _files.download_file(self, chat_id, file_id, destination=destination)

    def _read_download(
        self, response: httpx.Response, destination: str | os.PathLike[Any] | None
    ) -> bytes | Path:
        return _files._read_download(self, response, destination)

    def get_updates(self, since: int, *, limit: int | None = None) -> UpdatesResponse:
        return _updates.get_updates(self, since, limit=limit)

    @staticmethod
    def _empty_updates(since: int) -> UpdatesResponse:
        return _updates._empty_updates(since)

    def _remember_protocol_error(self, fragment: Any) -> None:
        return _updates._remember_protocol_error(self, fragment)

    @property
    def protocol_errors(self) -> tuple[Any, ...]:
        """Copies of the last 32 skipped raw fragments; may contain private data."""
        return _updates.protocol_errors(self)

    def websocket_events(
        self, *, stop: threading.Event | None = None
    ) -> Iterator[UpdateEvent]:
        """Yield live frames until disconnected; use get_updates to recover gaps.

        Close codes 4001/4003 refresh an available session and reconnect, at most
        three times with delays of 1, 2 and 4 seconds. Other failures propagate.
        ``stop`` interrupts receiving and backoff; an active HTTP refresh waits
        for the configured HTTP timeout. Use polling to recover event gaps.
        """
        yield from _websocket.websocket_events(self, stop=stop, pause_wait=pause)

    def _websocket_events_once(
        self, access_token: str, *, stop: threading.Event | None
    ) -> Iterator[UpdateEvent]:
        yield from _websocket._websocket_events_once(
            self, access_token, stop=stop, monotonic=time.monotonic
        )

    def poll(
        self,
        since: int,
        handler: Callable[[UpdateEvent], None],
        *,
        interval: float = 2.0,
        on_checkpoint: Callable[[int], None] | None = None,
        websocket: bool | None = None,
        workers: int = 1,
        min_fetch_interval: float = 0.2,
        retry_initial_delay: float = 1.0,
        retry_max_delay: float = 60.0,
        on_error: Callable[[Exception, UpdateEvent], ErrorAction | None] | None = None,
        handler_retries: int = 3,
        stop: threading.Event | None = None,
        chat_queues: bool = False,
        chat_queue_size: int = 64,
        source: str = "poll",
    ) -> None:
        """Process batches; checkpoint after every batch whose handlers finished.

        The next batch is requested immediately only when the previous one had
        events and moved the cursor forward; otherwise the loop pauses for
        ``interval``. With ``websocket=True`` a background WebSocket connection
        wakes the loop as soon as the server pushes a frame, while events are
        still read from ``/updates`` with the same cursor; requests for updates
        then start at least ``min_fetch_interval`` seconds apart. ``workers > 1``
        runs handlers of different chats in parallel threads, keeping order
        inside each chat.

        By default, the SDK's own client uses WebSocket wake-ups on the standard
        ITD origin, keeping events and checkpoints on HTTP. Custom clients and
        origins and overridden update providers retain periodic polling.
        ``websocket=False`` disables wake-ups;
        an unavailable automatic connection leaves periodic HTTP polling active.

        ``chat_queues=True`` reads ahead through bounded per-chat queues and
        checkpoints the contiguous completed prefix, using each event's
        ``event_seq``. ``chat_queue_size`` includes the running event. The
        default remains the batch barrier; see docs/CHAT_QUEUES.md.

        A network failure or HTTP 500/502/503/504 from ``/updates`` is repeated
        with the same cursor after a pause that doubles from
        ``retry_initial_delay`` up to ``retry_max_delay``. Other errors,
        including ``ResetRequired``, are raised.

        When a handler raises ``Exception``, ``on_error(exc, event)`` may return
        an ``ErrorAction``. Without a hook, or when it returns ``None``, the event
        is skipped and logged. ``STOP`` raises the error and leaves the batch
        without a checkpoint. ``RETRY`` runs the handler again up to
        ``handler_retries`` times, then skips; it can duplicate side effects. An
        error raised by the hook itself propagates. The hook may be called from
        worker threads.

        Set ``stop`` to finish the current batch, checkpoint and return.

        ``source="websocket"`` reads frames directly, using HTTP for bootstrap,
        gaps and disconnects. ``source="poll"`` (default) preserves HTTP polling
        and the optional websocket wake-up mode. See docs/WEBSOCKET_SOURCE.md.
        """
        return _updates.poll(
            self,
            since,
            handler,
            interval=interval,
            on_checkpoint=on_checkpoint,
            websocket=websocket,
            workers=workers,
            min_fetch_interval=min_fetch_interval,
            retry_initial_delay=retry_initial_delay,
            retry_max_delay=retry_max_delay,
            on_error=on_error,
            handler_retries=handler_retries,
            stop=stop,
            chat_queues=chat_queues,
            chat_queue_size=chat_queue_size,
            source=source,
            pause_wait=pause,
            monotonic=time.monotonic,
        )

    @staticmethod
    def _require_websocket() -> None:
        return _websocket._require_websocket()

    def _websocket_wakeups(
        self,
        wake: threading.Event,
        stop: threading.Event,
        *,
        refresh_auth: bool = True,
    ) -> None:
        return _websocket._websocket_wakeups(
            self, wake, stop, refresh_auth=refresh_auth
        )
