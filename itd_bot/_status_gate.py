"""Keep chat status requests ("typing") from overlapping with outgoing messages."""

from __future__ import annotations

import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext

_RETRY = 0.05


class _StatusGate:
    """Orders status requests and messages of one chat.

    A status request still in flight when a message is sent can reach the server
    after the message and show "typing" in a chat that has already been answered.
    The gate makes the two never overlap: a message waits for a running status
    request, and no status request starts while a message is being sent or during
    ``quiet`` seconds after it, so a handler that sends its answer and returns does
    not show a late status.
    """

    def __init__(
        self, quiet: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._lock = threading.Lock()
        self._quiet = quiet
        self._clock = clock
        self._sending = 0
        self._quiet_until = 0.0

    def run(self, attempt: Callable[[], float]) -> float:
        """Run a status attempt unless a message is being sent or was just sent.

        ``attempt`` returns the delay until the next one. When it is skipped, the
        returned delay says how long to wait before trying again.
        """
        with self._lock:
            if self._sending:
                return _RETRY
            remaining = self._quiet_until - self._clock()
            if remaining > 0:
                return remaining
            return attempt()

    @contextmanager
    def message(self) -> Iterator[None]:
        """Wrap a message request: wait for a running status request first."""
        with self._lock:
            self._sending += 1
        try:
            yield
        finally:
            with self._lock:
                self._sending -= 1
                self._quiet_until = self._clock() + self._quiet


class _StatusGates:
    """Per-chat gates that exist only while a handler shows a status in the chat."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gates: weakref.WeakValueDictionary[str, _StatusGate] = (
            weakref.WeakValueDictionary()
        )

    def gate(self, chat_id: str, quiet: float) -> _StatusGate:
        with self._lock:
            gate = self._gates.get(chat_id)
            if gate is None:
                gate = self._gates[chat_id] = _StatusGate(quiet)
            return gate

    def message(self, chat_id: str) -> AbstractContextManager[None]:
        with self._lock:
            gate = self._gates.get(chat_id)
        return gate.message() if gate is not None else nullcontext()
