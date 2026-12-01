from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx

from . import _files, _transport, _updates, _websocket
from ._messenger import _MessengerAPI
from ._status_gate import _StatusGates
from ._transport import _id
from .actions import ChatAction, ChatActionHandle, ProgressSource
from .environment import _environment_options
from .errors import APIError as APIError
from .errors import ProtocolError as ProtocolError
from .errors import RateLimitError as RateLimitError
from .errors import ResetRequired as ResetRequired
from .polling import (
    ErrorAction,
)
from .post import Post
from .rate_limits import RateLimiter
from .schemas import (
    SendResponse,
    UpdateEvent,
    UpdatesResponse,
    UploadFinalizeResponse,
)
from .user import User

_log = logging.getLogger(__name__)


class Bot(_MessengerAPI):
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
        self._updates = _updates._Updates(on_protocol_error)
        self._status_gates = _StatusGates()
        self._poll_options: dict[str, Any] = {}
        self._dispatcher_options: dict[str, Any] = {}
        self._transport = _transport._Transport(
            token,
            base_url=base_url,
            timeout=timeout,
            client=client,
            refresh_token=refresh_token,
            session_path=session_path,
            limiter=limiter,
            get_retries=get_retries,
        )

    @property
    def base_url(self) -> str:
        return self._transport.base_url

    @base_url.setter
    def base_url(self, value: str) -> None:
        self._transport.base_url = value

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

    @property
    def refresh_count(self) -> int:
        return self._transport.refresh_count

    def __enter__(self) -> Bot:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        self._transport.close()

    def set_token(self, token: str) -> None:
        self._transport.set_token(token)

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
            self._transport,
            source,
            filename=filename,
            mime=mime,
            metadata=metadata,
            on_progress=on_progress,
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
        uploaded = self.upload_file(
            source,
            filename=filename,
            mime=mime,
            metadata=metadata,
            on_progress=on_progress,
        )
        return self.send_message(
            chat_id,
            text,
            reply_to_id=reply_to_id,
            attachments=[uploaded["fileId"]],
            client_message_id=client_message_id,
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
        if compress:
            source, filename, mime, metadata = _files.prepare_photo_source(
                source, filename, metadata
            )
        return self.send_file(
            chat_id,
            source,
            text=caption,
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
        if not compress:
            return self.send_file(chat_id, source, text=caption, **kwargs)
        with _files.prepare_video(source) as (output_path, original_name):
            name = Path(kwargs.pop("filename", None) or original_name).stem + ".mp4"
            kwargs.pop("mime", None)
            return self.send_file(
                chat_id,
                output_path,
                text=caption,
                filename=name,
                mime="video/mp4",
                **kwargs,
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
        return self.send_file(chat_id, source, text=caption, **kwargs)

    def send_audio(
        self,
        chat_id: str,
        source: str | os.PathLike[Any] | bytes,
        *,
        caption: str = "",
        **kwargs: Any,
    ) -> SendResponse:
        return self.send_music(chat_id, source, caption=caption, **kwargs)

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

    def download_banner(self, url: str, destination: str | os.PathLike[Any]) -> Path:
        """Download a profile banner from ITD's CDN without sending authentication."""
        return _files.download_banner(self._transport, url, destination)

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

    def create_file_session(self) -> None:
        """Create the short-lived browser file cookie in this client's cookie jar."""
        return _files.create_file_session(self._transport)

    def download_file(
        self,
        chat_id: str,
        file_id: str,
        *,
        destination: str | os.PathLike[Any] | None = None,
    ) -> bytes | Path:
        """Resolve a chat attachment and download it; destination streams to a new file."""
        return _files.download_file(
            self._transport,
            self.get_file_links(chat_id, [file_id]),
            file_id,
            destination=destination,
        )

    def get_updates(self, since: int, *, limit: int | None = None) -> UpdatesResponse:
        return self._updates.get(self.request, since, limit=limit)

    @property
    def protocol_errors(self) -> tuple[Any, ...]:
        """Copies of the last 32 skipped raw fragments; may contain private data."""
        return self._updates.protocol_errors

    def websocket_events(
        self, *, stop: threading.Event | None = None
    ) -> Iterator[UpdateEvent]:
        """Yield live frames until disconnected; use get_updates to recover gaps.

        Close codes 4001/4003 refresh an available session and reconnect, at most
        three times with delays of 1, 2 and 4 seconds. Other failures propagate.
        ``stop`` interrupts receiving and backoff; an active HTTP refresh waits
        for the configured HTTP timeout. Use polling to recover event gaps.
        """
        yield from _websocket.websocket_events(self._transport, stop=stop)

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
        origins retain periodic polling.
        ``websocket=False`` disables wake-ups;
        an unavailable automatic connection leaves periodic HTTP polling active.

        ``chat_queues=True`` reads ahead through bounded per-chat queues and
        checkpoints the contiguous completed prefix, using each event's
        ``event_seq``. ``chat_queue_size`` includes the running event. The
        default remains the batch barrier; see docs/USAGE.md.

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
        and the optional websocket wake-up mode. See docs/USAGE.md.
        """
        return _updates.poll(
            self.get_updates,
            since,
            handler,
            transport=self._transport,
            ws_events=self.websocket_events,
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
        )
