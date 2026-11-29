from __future__ import annotations

import logging
import signal
import threading
import time

import httpx
import pytest
from helpers import Transport

from itd_bot import (
    APIError,
    Dispatcher,
    ErrorAction,
    ProtocolError,
    RateLimitError,
    ResetRequired,
    SessionStorageError,
    UploadQuotaError,
)


class Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def fixed_jitter(monkeypatch):
    monkeypatch.setattr("itd_bot.polling.random.random", lambda: 0.0)


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr("itd_bot.polling.time.sleep", calls.append)
    return calls


def batch(events, seq):
    return {"events": events, "reset_required": False, "next_event_seq": seq}


def feed(monkeypatch, bot, script):
    """Make get_updates replay script (batches or exceptions), then raise Stop."""
    cursors, items = [], list(script)

    def updates(cursor):
        cursors.append(cursor)
        if not items:
            raise Stop
        item = items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(bot, "get_updates", updates)
    return cursors


def new_message(chat="a", n=0, text="private-text"):
    return {
        "type": "new_message",
        "chat_id": chat,
        "n": n,
        "message": {"sender_id": "u", "message_id": str(n), "text": text},
    }


def test_backoff_doubles_resets_after_success_and_keeps_cursor(monkeypatch, sleeps):
    bot = Transport().bot()
    cursors = feed(
        monkeypatch,
        bot,
        [
            httpx.ConnectError("down"),
            APIError(502, "bad gateway"),
            APIError(503, "unavailable"),
            batch([{"type": "x"}], 1),
            httpx.ReadTimeout("slow"),
        ],
    )
    checkpoints = []
    with pytest.raises(Stop):
        bot.poll(0, lambda event: None, on_checkpoint=checkpoints.append)
    assert cursors == [0, 0, 0, 0, 1, 1]
    assert sleeps == [1.0, 2.0, 4.0, 1.0]
    assert checkpoints == [1]
    bot.close()


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
        APIError(500, "boom"),
        APIError(502, "boom"),
        APIError(503, "boom"),
        APIError(504, "boom"),
    ],
)
def test_transient_poll_errors_are_retried(monkeypatch, sleeps, error):
    bot = Transport().bot()
    cursors = feed(monkeypatch, bot, [error, batch([], 3)])
    with pytest.raises(Stop):
        bot.poll(3, lambda e: None)
    assert cursors == [3, 3, 3] and sleeps == [1.0, 2.0]
    bot.close()


@pytest.mark.parametrize(
    "error",
    [
        APIError(400, "bad"),
        APIError(401, "bad"),
        APIError(403, "bad"),
        APIError(404, "bad"),
        APIError(501, "bad"),
        UploadQuotaError(503, "quota"),
        ProtocolError("bad"),
        ResetRequired({}),
        SessionStorageError("bad"),
        ValueError("bad"),
        TypeError("bad"),
    ],
)
def test_other_poll_errors_are_raised_at_once(monkeypatch, sleeps, error):
    bot = Transport().bot()
    cursors = feed(monkeypatch, bot, [error])
    with pytest.raises(type(error)):
        bot.poll(0, lambda e: None)
    assert cursors == [0] and sleeps == []
    bot.close()


def test_rate_limit_keeps_its_own_pause(monkeypatch, sleeps):
    bot = Transport().bot()
    limited = RateLimitError(retry_after_seconds=7)
    feed(monkeypatch, bot, [limited, httpx.ConnectError("down")])
    with pytest.raises(Stop):
        bot.poll(0, lambda e: None)
    assert sleeps == [7, 1.0]
    bot.close()


def test_on_error_stop_raises_and_skips_checkpoint(monkeypatch):
    bot = Transport().bot()
    events = [new_message(n=1), new_message(n=2), new_message(n=3)]
    feed(monkeypatch, bot, [batch(events, 3)])
    handled, checkpoints, seen = [], [], []

    def handler(event):
        handled.append(event["n"])
        if event["n"] == 2:
            raise RuntimeError("failed")

    def hook(exc, event):
        seen.append((type(exc), event["n"]))
        return ErrorAction.STOP

    with pytest.raises(RuntimeError):
        bot.poll(0, handler, on_error=hook, on_checkpoint=checkpoints.append)
    assert handled == [1, 2] and checkpoints == [] and seen == [(RuntimeError, 2)]
    bot.close()


def test_on_error_retry_repeats_then_skips(monkeypatch, sleeps, caplog):
    bot = Transport().bot()
    feed(monkeypatch, bot, [batch([new_message(n=1), new_message(n=2)], 2)])
    calls, hooks, checkpoints = [], [], []

    def handler(event):
        calls.append(event["n"])
        if event["n"] == 1:
            raise RuntimeError("failed")

    def hook(exc, event):
        hooks.append(event["n"])
        return ErrorAction.RETRY

    with caplog.at_level(logging.WARNING, logger="itd_bot"):
        with pytest.raises(Stop):
            bot.poll(
                0,
                handler,
                on_error=hook,
                handler_retries=2,
                on_checkpoint=checkpoints.append,
            )
    assert calls == [1, 1, 1, 2] and hooks == [1, 1, 1]
    assert sleeps == [1.0, 2.0] and checkpoints == [2]
    levels = [r.levelno for r in caplog.records]
    assert levels == [logging.WARNING, logging.WARNING, logging.ERROR]
    assert "private-text" not in caplog.text
    bot.close()


def chat_events():
    return [
        new_message("a", 1),
        new_message("a", 2),
        new_message("b", 3),
        new_message("b", 4),
    ]


def test_workers_stop_lets_started_handlers_finish_and_skips_checkpoint(
    monkeypatch,
):
    bot = Transport().bot()
    feed(monkeypatch, bot, [batch(chat_events(), 4)])
    both_started = threading.Barrier(2, timeout=5)
    finished, checkpoints = [], []

    def handler(event):
        if event["n"] in (1, 3):
            both_started.wait()
        if event["n"] == 1:
            raise RuntimeError("failed")
        finished.append(event["n"])

    with pytest.raises(RuntimeError):
        bot.poll(
            0,
            handler,
            workers=2,
            on_error=lambda e, ev: ErrorAction.STOP,
            on_checkpoint=checkpoints.append,
        )
    assert 3 in finished and checkpoints == []
    bot.close()


@pytest.mark.parametrize("workers", [1, 3])
def test_stop_during_batch_finishes_it_and_leaks_no_threads(monkeypatch, workers):
    bot = Transport().bot()
    cursors = feed(monkeypatch, bot, [batch(chat_events(), 4)])
    stop, handled, checkpoints = threading.Event(), [], []
    lock = threading.Lock()

    def handler(event):
        stop.set()
        with lock:
            handled.append(event["n"])

    bot.poll(0, handler, workers=workers, stop=stop, on_checkpoint=checkpoints.append)
    assert sorted(handled) == [1, 2, 3, 4] and checkpoints == [4] and cursors == [0]
    # An earlier test may leave pool threads winding down (shutdown(wait=False) after an error).
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(
        t.name.startswith("itd-handler") for t in threading.enumerate()
    ):
        time.sleep(0.01)
    assert not [t for t in threading.enumerate() if t.name.startswith("itd-handler")]
    bot.close()


class FakeSignals:
    """Record signal.signal calls without touching the real process."""

    def __init__(self, monkeypatch):
        self.handlers = {}
        self.calls = []
        self.originals = {}
        monkeypatch.setattr("itd_bot.polling.signal.signal", self.signal)

    def signal(self, signum, handler):
        self.calls.append((signum, handler))
        original = self.originals.setdefault(signum, object())
        previous = self.handlers.get(signum, original)
        self.handlers[signum] = handler
        return previous


def poll_probe(captured, body=None):
    def poll(since, handler, **kwargs):
        captured.update(kwargs)
        if body is not None:
            body(kwargs)

    return poll


def test_signals_are_installed_and_restored(monkeypatch):
    fake = FakeSignals(monkeypatch)
    bot = Transport().bot()
    router = Dispatcher(bot, self_user_id="self")
    names = [n for n in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, n)]
    expected = {getattr(signal, n) for n in names}
    captured = {}

    def body(kwargs):
        assert set(fake.handlers) == expected
        assert all(callable(h) for h in fake.handlers.values())
        assert not kwargs["stop"].is_set()
        fake.handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert kwargs["stop"].is_set()

    monkeypatch.setattr(bot, "poll", poll_probe(captured, body))
    router.run_polling(0)
    assert fake.handlers == fake.originals
    assert len(fake.calls) == 2 * len(expected)
    bot.close()


class EndOfBatches(Exception):
    pass


def update_batch(events, seq):
    return {"events": events, "reset_required": False, "next_event_seq": seq}


def test_poll_pauses_only_after_empty_batch(monkeypatch):
    bot = Transport().bot()
    batches = [
        update_batch([{"type": "x"}], 1),
        update_batch([{"type": "x"}], 2),
        update_batch([], 2),
    ]
    calls, sleeps, checkpoints = [], [], []

    def updates(cursor):
        calls.append(cursor)
        return batches.pop(0)

    def sleep(seconds):
        sleeps.append((seconds, len(calls)))
        raise EndOfBatches

    monkeypatch.setattr(bot, "get_updates", updates)
    monkeypatch.setattr("itd_bot.polling.time.sleep", sleep)
    with pytest.raises(EndOfBatches):
        bot.poll(0, lambda event: None, on_checkpoint=checkpoints.append)
    assert calls == [0, 1, 2]
    assert checkpoints == [1, 2, 2]
    assert sleeps == [(2.0, 3)]
    bot.close()
