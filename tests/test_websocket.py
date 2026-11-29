from __future__ import annotations

import json
import queue
import threading
import types

import httpx
import pytest
from helpers import (
    BASE,
    FAR_FUTURE,
    Clock,
    Transport,
    install_websocket,
    jwt,
    patch_clock,
    strict_limiter,
)

import itd_bot._websocket as ws_module
from itd_bot import (
    APIError,
    Bot,
    ErrorAction,
    ProtocolError,
    RateLimitError,
    ResetRequired,
)
from itd_bot._websocket import _websocket_wakeups
from itd_bot._ws_source import WebSocketUpdates

EVENT = {"type": "fixture", "event_seq": 1}


def batch(events=None):
    return httpx.Response(
        200,
        json={
            "events": events or [],
            "next_event_seq": 1 if events else 0,
            "reset_required": False,
        },
    )


def owned_bot(monkeypatch, answer, **options):
    real_client = httpx.Client
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return real_client(transport=httpx.MockTransport(answer))

    monkeypatch.setattr("itd_bot._transport.httpx.Client", create)
    return Bot("FICTIONAL_TOKEN", **options), calls


@pytest.mark.parametrize(
    "owned,option,expected",
    [
        (True, None, True),
        (True, False, False),
        (False, None, False),
        (False, True, True),
    ],
)
def test_wakeups_respect_custom_clients_and_explicit_false(
    monkeypatch, owned, option, expected
):
    if owned:
        bot, _ = owned_bot(monkeypatch, lambda request: batch([EVENT]))
    else:
        client = httpx.Client(
            transport=httpx.MockTransport(lambda request: batch([EVENT]))
        )
        bot = Bot("FICTIONAL_TOKEN", client=client)
    starts, handled, checkpoints = [], [], []
    stop = threading.Event()

    def wakeups(transport, wake, finished, **kwargs):
        starts.append(True)
        wake.set()
        finished.wait(3)

    def handle(event):
        handled.append(event)
        stop.set()

    monkeypatch.setattr("itd_bot._websocket._require_websocket", lambda: None)
    monkeypatch.setattr("itd_bot._websocket._websocket_wakeups", wakeups)
    with bot:
        kwargs = {} if option is None else {"websocket": option}
        bot.poll(0, handle, stop=stop, on_checkpoint=checkpoints.append, **kwargs)
    assert bool(starts) == expected
    assert handled == [EVENT] and checkpoints == [1]
    if not owned:
        assert not client.is_closed
        client.close()


def test_overridden_update_provider_does_not_disable_automatic_websocket(monkeypatch):
    bot, _ = owned_bot(monkeypatch, lambda request: pytest.fail("unexpected HTTP"))
    stop, starts = threading.Event(), []
    monkeypatch.setattr(
        bot,
        "get_updates",
        lambda since: {"events": [EVENT], "next_event_seq": 1, "reset_required": False},
    )
    monkeypatch.setattr(
        "itd_bot._websocket._websocket_wakeups",
        lambda *args, **kwargs: starts.append(True),
    )
    with bot:
        bot.poll(0, lambda event: stop.set(), stop=stop)
    assert stop.is_set() and starts


TOKEN = "fictional-access-token"


class BadStatus(Exception):
    """Same attributes as ``websocket.WebSocketBadStatusException``."""

    def __init__(self, status_code, resp_headers=None, resp_body=None):
        super().__init__(f"handshake status {status_code}")
        self.status_code = status_code
        self.resp_headers = resp_headers
        self.resp_body = resp_body


class SocketTimeout(Exception):
    """Same role as ``websocket.WebSocketTimeoutException``."""


class FakeConnection:
    """Plays back ``frames``: text, bytes, ``None``, an exception, or a callable."""

    def __init__(self, frames=(), *, status=101):
        self.handshake_response = types.SimpleNamespace(status=status)
        self.frames = list(frames)
        self.sent: list[str] = []
        self.timeouts: list[float] = []
        self.closed = False

    def recv_data(self, control_frame=False):
        if not self.frames:
            raise AssertionError("recv called more often than scripted")
        item = self.frames.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return 1, item

    def send(self, data):
        self.sent.append(data)

    def settimeout(self, value):
        self.timeouts.append(value)

    def close(self):
        self.closed = True


class Connector:
    def __init__(self, connection=None, error=None):
        self.connection, self.error, self.calls = connection, error, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return self.connection


def install(monkeypatch, connector):
    from websocket import ABNF

    module = types.ModuleType("websocket")
    module.ABNF = ABNF
    module.WebSocketBadStatusException = BadStatus
    module.WebSocketTimeoutException = SocketTimeout
    module.create_connection = connector
    install_websocket(monkeypatch, module)


def make_bot(**kwargs):
    kwargs.setdefault("limiter", strict_limiter())
    return Transport().bot(token=TOKEN, **kwargs)


def after(clock, seconds, result):
    """Frame that first moves the clock forward."""

    def run():
        clock.advance(seconds)
        return result

    return run


@pytest.fixture
def clock(monkeypatch):
    fake = Clock(0.0)
    patch_clock(monkeypatch, ws_module, fake)
    return fake


def test_connection_uses_the_secure_url_and_keeps_the_token_out_of_it(monkeypatch):
    connection = FakeConnection([None])
    connector = Connector(connection)
    install(monkeypatch, connector)
    with pytest.raises(ProtocolError):
        next(make_bot().websocket_events())
    ((url, kwargs),) = connector.calls
    assert url == (
        "wss://example.test/api/v1/messenger/ws?capabilities=chat_settings_v2"
    )
    assert TOKEN not in url
    assert kwargs["subprotocols"] == ["itd.messenger.v1", "bearer." + TOKEN]
    assert kwargs["origin"] == "https://example.test"
    assert kwargs["redirect_limit"] == 0 and kwargs["timeout"] == 5


@pytest.mark.parametrize(
    ("headers", "body", "seconds"),
    [
        ({"Retry-After": "11"}, b"{}", 11),
        ({"Retry-After": "4"}, b'{"error": {"retry_after": 20}}', 20),
        (None, None, 30),
    ],
    ids=["header", "body-wins-when-longer", "nothing-given"],
)
def test_handshake_429_becomes_a_cooldown_that_blocks_the_next_attempt(
    monkeypatch, headers, body, seconds
):
    connector = Connector(error=BadStatus(429, resp_headers=headers, resp_body=body))
    install(monkeypatch, connector)
    bot = make_bot()
    with pytest.raises(RateLimitError) as first:
        next(bot.websocket_events())
    assert first.value.retry_after_seconds == seconds
    assert not first.value.locally_blocked
    assert isinstance(first.value.__context__, BadStatus)
    with pytest.raises(RateLimitError) as second:
        next(bot.websocket_events())
    assert second.value.locally_blocked
    assert len(connector.calls) == 1


@pytest.mark.parametrize(
    "frame",
    ["{not json", "<html>", b"\xff\xfe\xfd"],
    ids=["truncated", "html", "binary"],
)
def test_frame_that_is_not_json_is_a_protocol_error(monkeypatch, frame):
    connection = FakeConnection([frame])
    install(monkeypatch, Connector(connection))
    with pytest.raises(ProtocolError, match="Invalid WebSocket frame"):
        next(make_bot().websocket_events())
    assert connection.closed


def test_pong_is_never_yielded_and_counts_as_a_sign_of_life(monkeypatch, clock):
    connection = FakeConnection(
        [
            after(clock, 10, "pong"),
            after(clock, 10, b"pong"),
            after(clock, 10, '{"type": "event"}'),
        ]
    )
    install(monkeypatch, Connector(connection))
    events = make_bot().websocket_events()
    assert next(events) == {"type": "event"}
    assert clock.now == 30  # 30 s without an event, but never 15 s without a frame
    events.close()
    assert connection.closed


def test_silence_for_fifteen_seconds_is_a_heartbeat_timeout(monkeypatch, clock):
    connection = FakeConnection([after(clock, 6, SocketTimeout()) for _ in range(3)])
    install(monkeypatch, Connector(connection))
    with pytest.raises(ProtocolError, match="heartbeat timed out"):
        next(make_bot().websocket_events())
    assert connection.sent == ["ping", "ping"]
    assert connection.closed and connection.frames == []


def close_frame(code):
    return 8, code.to_bytes(2, "big") + b"private-fictional-reason"


class Socket:
    def __init__(self, frames):
        self.frames = list(frames)
        self.handshake_response = types.SimpleNamespace(status=101)
        self.closed = False

    def recv(self):
        raise AssertionError("recv loses the close code")

    def recv_data(self, control_frame=False):
        assert control_frame is True
        item = self.frames.pop(0)
        return item() if callable(item) else item

    def settimeout(self, value):
        pass

    def send(self, value):
        pass

    def close(self):
        self.closed = True


def install_sockets(monkeypatch, sockets):
    sockets = iter(sockets)
    calls = []

    def connect(url, **kwargs):
        calls.append((url, kwargs))
        return next(sockets)

    module = types.ModuleType("websocket")
    module.create_connection = connect
    module.WebSocketBadStatusException = type("BadStatus", (Exception,), {})
    module.WebSocketTimeoutException = type("SocketTimeout", (Exception,), {})
    module.ABNF = types.SimpleNamespace(OPCODE_CLOSE=8, OPCODE_PING=9, OPCODE_PONG=10)
    install_websocket(monkeypatch, module)
    waits = []
    monkeypatch.setattr(
        "itd_bot._websocket.pause", lambda stop, delay: waits.append(delay) or False
    )
    return calls, waits


def refreshing_bot(client, **kwargs):
    return Bot(
        jwt("self"),
        refresh_token="fictional-refresh",
        session_path=None,
        base_url=BASE,
        client=client,
        **kwargs,
    )


@pytest.mark.parametrize("code", [4001, 4003])
def test_auth_close_refreshes_and_reconnects_with_new_token(monkeypatch, caplog, code):
    first = Socket([close_frame(code)])
    second = Socket([(1, b'{"type":"presence","unknown":true}')])
    calls, waits = install_sockets(monkeypatch, [first, second])
    fresh = jwt("self", FAR_FUTURE + 60)

    def refreshed(request):
        assert first.closed
        assert request.method == "POST"
        assert request.url.path == "/api/v1/auth/refresh"
        return httpx.Response(200, json={"accessToken": fresh})

    transport = Transport(refreshed)
    with transport.client() as client:
        current = refreshing_bot(client)
        stream = current.websocket_events()
        assert next(stream) == {"type": "presence", "unknown": True}
        stream.close()
        assert current.refresh_count == 1
    assert waits == [1.0]
    assert len(transport.requests) == 1 and len(calls) == 2
    assert calls[0][1]["subprotocols"] == ["itd.messenger.v1", "bearer." + jwt("self")]
    assert calls[1][1]["subprotocols"] == ["itd.messenger.v1", "bearer." + fresh]
    assert first.closed and second.closed
    assert "private-fictional-reason" not in caplog.text
    assert jwt("self") not in caplog.text and fresh not in caplog.text


@pytest.mark.parametrize("code", [1000, 4000, 4002])
def test_other_close_codes_do_not_refresh_or_reconnect(monkeypatch, code):
    socket = Socket([close_frame(code)])
    calls, waits = install_sockets(monkeypatch, [socket])
    transport = Transport()
    with transport.client() as client:
        with pytest.raises(ProtocolError, match="WebSocket closed"):
            next(refreshing_bot(client).websocket_events())
    assert len(calls) == 1 and socket.closed
    assert transport.requests == [] and waits == []


@pytest.mark.parametrize("code", [4001, 4003])
def test_automatic_wakeup_auth_close_does_not_rotate_http_session(monkeypatch, code):
    socket = Socket([close_frame(code)])
    calls, _ = install_sockets(monkeypatch, [socket])

    class Stop(threading.Event):
        def wait(self, timeout=None):
            self.set()
            return True

    transport = Transport()
    with transport.client() as client:
        current = refreshing_bot(client)
        current.set_token(jwt("self", FAR_FUTURE))
        wake = threading.Event()
        _websocket_wakeups(
            current._transport,
            wake,
            Stop(),
            refresh_auth=False,
            events=current.websocket_events,
        )
        assert current.refresh_count == 0 and wake.is_set()
    assert len(calls) == 1 and socket.closed and transport.requests == []


class ServerTimeout(Exception):
    pass


class Server:
    def __init__(self, monkeypatch):
        self.frames = queue.Queue()
        self.ready = threading.Event()
        self.consumed = threading.Event()
        self.connections = []
        self.calls = []
        server = self

        class Connection:
            handshake_response = types.SimpleNamespace(status=101)

            def __init__(self):
                self.closed = False

            def recv_data(self, control_frame=True):
                try:
                    frame = server.frames.get(timeout=0.01)
                except queue.Empty:
                    raise ServerTimeout from None
                server.consumed.set()
                return frame

            def settimeout(self, value):
                pass

            def send(self, value):
                assert value == "ping"

            def close(self):
                self.closed = True

        def connect(url, **kwargs):
            server.calls.append((url, kwargs))
            connection = Connection()
            server.connections.append(connection)
            server.ready.set()
            return connection

        install_websocket(
            monkeypatch,
            types.SimpleNamespace(
                create_connection=connect,
                WebSocketTimeoutException=ServerTimeout,
                ABNF=types.SimpleNamespace(
                    OPCODE_CLOSE=8, OPCODE_PING=9, OPCODE_PONG=10
                ),
            ),
        )

    def send(self, frame):
        self.frames.put((1, json.dumps(frame)))

    def close(self, code=1000):
        self.frames.put((8, code.to_bytes(2, "big")))


def sequenced_frame(seq, *, chat="chat-1", typ="new_message", count=None):
    result = {
        "type": typ,
        "chat_id": chat,
        "event_seq": seq,
        "message": {"message_id": str(seq), "sender_id": "user-1", "text": "fictional"},
        "future": {"x": 1},
    }
    if count is not None:
        result["event_seq_count"] = count
    return result


def updates_response(events=(), cursor=0):
    return httpx.Response(
        200,
        json={
            "events": list(events),
            "next_event_seq": cursor,
            "reset_required": False,
        },
    )


def run(bot, handler, stop, *, queued=False, **options):
    guard = threading.Timer(4, stop.set)
    guard.start()
    try:
        bot.poll(
            0,
            handler,
            source="websocket",
            chat_queues=queued,
            stop=stop,
            interval=0.001,
            min_fetch_interval=0,
            retry_initial_delay=0.001,
            retry_max_delay=0.002,
            **options,
        )
    finally:
        stop.set()
        guard.cancel()


@pytest.mark.parametrize("legacy_flag", [False, True])
@pytest.mark.parametrize("queued", [False, True])
def test_contiguous_frames_use_one_socket_and_preserve_fields_without_get_per_frame(
    monkeypatch, queued, legacy_flag
):
    server, stop = Server(monkeypatch), threading.Event()
    reads, seen, checkpoints = [], [], []

    def answer(request):
        assert server.ready.wait(2)
        assert request.url.params["capabilities"] == "chat_settings"
        reads.append(int(request.url.params["since"]))
        if len(reads) == 2:
            for seq in range(1, 21):
                server.send(sequenced_frame(seq))
        return updates_response()

    transport = Transport(default=answer)

    def handle(frame):
        seen.append(frame)
        if frame["event_seq"] == 20:
            stop.set()

    run(
        transport.bot(limiter=strict_limiter()),
        handle,
        stop,
        queued=queued,
        websocket=legacy_flag,
        on_checkpoint=checkpoints.append,
    )
    assert seen == [sequenced_frame(seq) for seq in range(1, 21)]
    assert 1 <= len(reads) <= 3 and set(reads) == {0}
    assert checkpoints[-1] == 20
    assert len(server.calls) == 1 and all(c.closed for c in server.connections)
    assert "capabilities=chat_settings_v2" in server.calls[0][0]
    assert all(request.method == "GET" for request in transport.requests)


@pytest.mark.parametrize("queued", [False, True])
def test_gap_fetches_from_cursor_then_delivers_pending_frame_in_order(
    monkeypatch, queued
):
    server, stop = Server(monkeypatch), threading.Event()
    reads, seen = [], []

    def answer(request):
        assert server.ready.wait(2)
        since = int(request.url.params["since"])
        reads.append(since)
        if len(reads) == 2:
            server.send(sequenced_frame(1))
        return (
            updates_response([sequenced_frame(2)], 2)
            if since == 1
            else updates_response()
        )

    def handle(frame):
        seen.append(frame["event_seq"])
        if seen == [1]:
            server.send(sequenced_frame(3))
        if frame["event_seq"] == 3:
            stop.set()

    transport = Transport(default=answer)
    run(transport.bot(limiter=strict_limiter()), handle, stop, queued=queued)
    assert seen == [1, 2, 3] and 1 in reads


@pytest.mark.parametrize("queued", [False, True])
def test_count_covers_merged_events_and_duplicates_are_skipped(monkeypatch, queued):
    server, stop = Server(monkeypatch), threading.Event()
    calls, seen = [], []

    def answer(request):
        assert server.ready.wait(2)
        calls.append(1)
        if len(calls) == 2:
            server.send(sequenced_frame(2, count=2))
            server.send(sequenced_frame(2, count=2))
            server.send(sequenced_frame(1))
            server.send(sequenced_frame(3))
        return updates_response()

    def handle(frame):
        seen.append(frame["event_seq"])
        if frame["event_seq"] == 3:
            stop.set()

    run(
        Transport(default=answer).bot(limiter=strict_limiter()),
        handle,
        stop,
        queued=queued,
    )
    assert seen == [2, 3] and len(calls) <= 3


@pytest.mark.parametrize("queued", [False, True])
def test_unsequenced_presence_and_typing_do_not_advance_cursor(monkeypatch, queued):
    server, stop = Server(monkeypatch), threading.Event()
    calls, seen, checkpoints = [], [], []
    raw = [
        {"type": "presence", "user_id": "user-1", "online": True, "future": 1},
        {"type": "typing", "chat_id": "chat-1", "user_id": "user-1", "event_seq": None},
    ]

    def answer(request):
        assert server.ready.wait(2)
        calls.append(1)
        if len(calls) == 2:
            for frame in raw:
                server.send(frame)
        return updates_response()

    def handle(frame):
        seen.append(frame)
        if len(seen) == 2:
            stop.set()

    run(
        Transport(default=answer).bot(limiter=strict_limiter()),
        handle,
        stop,
        queued=queued,
        on_checkpoint=checkpoints.append,
    )
    assert seen == raw and all(cursor == 0 for cursor in checkpoints)


@pytest.mark.parametrize("failure", ["reset", "forbidden", "checkpoint", "handler"])
def test_fatal_errors_close_source_and_do_not_hide_reset(monkeypatch, failure):
    server, stop = Server(monkeypatch), threading.Event()
    calls, checkpoints = [], []

    def answer(request):
        assert server.ready.wait(2)
        calls.append(1)
        if failure == "reset":
            return httpx.Response(200, json={"reset_required": True})
        if failure == "forbidden":
            return httpx.Response(403, json={})
        if len(calls) == 2:
            server.send(sequenced_frame(1))
        return updates_response()

    def handle(frame):
        if failure == "handler":
            raise RuntimeError("fictional failure")

    def checkpoint(cursor):
        if cursor:
            checkpoints.append(cursor)
            raise RuntimeError("fictional checkpoint failure")

    expected = (
        ResetRequired
        if failure == "reset"
        else APIError
        if failure == "forbidden"
        else RuntimeError
    )
    with pytest.raises(expected):
        run(
            Transport(default=answer).bot(limiter=strict_limiter()),
            handle,
            stop,
            on_checkpoint=checkpoint,
            on_error=lambda exc, sequenced_frame: ErrorAction.STOP,
        )
    assert server.connections and all(c.closed for c in server.connections)


def test_buffer_backpressure_is_bounded_and_close_unblocks_reader(monkeypatch):
    import itd_bot._ws_source as module

    server = Server(monkeypatch)
    full = threading.Event()

    class ObservedQueue(queue.Queue):
        def put(self, value, **kwargs):
            if self.full():
                full.set()
            return super().put(value, **kwargs)

    monkeypatch.setattr(
        module,
        "queue",
        types.SimpleNamespace(Queue=ObservedQueue, Empty=queue.Empty, Full=queue.Full),
    )
    bot = Transport().bot(limiter=strict_limiter())
    source = WebSocketUpdates(
        bot.get_updates,
        bot._transport,
        threading.Event(),
        None,
        capacity=1,
        min_http_interval=0,
    )
    try:
        server.send(sequenced_frame(1))
        assert full.wait(2)
        assert source._buffer.qsize() == 1
    finally:
        source.close()
    assert not source._thread.is_alive() and all(
        connection.closed for connection in server.connections
    )
