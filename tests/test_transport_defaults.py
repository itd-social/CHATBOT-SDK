import threading

import httpx
import pytest

from itd_bot import Bot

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


def test_owned_client_enables_http2_and_preserves_pool_limits(monkeypatch):
    bot, calls = owned_bot(monkeypatch, lambda request: batch())
    assert calls[0]["http2"] is True
    limits = calls[0]["limits"]
    assert (limits.max_connections, limits.max_keepalive_connections) == (100, 20)
    assert limits.keepalive_expiry == 60
    bot.close()
    assert bot._transport._client.is_closed


def test_missing_http2_dependency_falls_back_before_any_request(monkeypatch):
    real_client, calls, requests = httpx.Client, [], []

    def answer(request):
        requests.append(request)
        return batch()

    def create(**kwargs):
        calls.append(kwargs)
        if kwargs.get("http2"):
            raise ImportError("h2 unavailable")
        return real_client(transport=httpx.MockTransport(answer))

    monkeypatch.setattr("itd_bot._transport.httpx.Client", create)
    with Bot("FICTIONAL_TOKEN"):
        assert len(calls) == 2 and not requests
        assert calls[0]["http2"] is True
        assert not calls[1].get("http2")


def test_owned_client_does_not_retry_an_uncertain_write(monkeypatch):
    requests = []

    def answer(request):
        requests.append(request)
        raise httpx.RemoteProtocolError("connection closed")

    bot, _ = owned_bot(monkeypatch, answer)
    with bot, pytest.raises(httpx.RemoteProtocolError):
        bot.send_message("fictional-chat", "hello")
    assert len(requests) == 1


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


def test_automatic_signal_fetches_http_events_with_the_same_cursor(monkeypatch):
    first_fetch = threading.Event()
    stop, cursors, seen = threading.Event(), [], []

    def answer(request):
        cursors.append(request.url.params["since"])
        if len(cursors) == 1:
            first_fetch.set()
            return batch()
        return batch([EVENT])

    bot, _ = owned_bot(monkeypatch, answer)

    def wakeups(transport, wake, finished, **kwargs):
        assert first_fetch.wait(3)
        wake.set()
        finished.wait(3)

    def handle(event):
        seen.append(event)
        stop.set()

    monkeypatch.setattr("itd_bot._websocket._require_websocket", lambda: None)
    monkeypatch.setattr("itd_bot._websocket._websocket_wakeups", wakeups)
    with bot:
        bot.poll(0, handle, interval=30, stop=stop)
    assert cursors == ["0", "0"] and seen == [EVENT]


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


@pytest.mark.parametrize(
    "option,source,raises",
    [(None, "poll", False), (True, "poll", True), (None, "websocket", True)],
)
def test_missing_websocket_only_falls_back_for_automatic_mode(
    monkeypatch, option, source, raises
):
    bot, _ = owned_bot(monkeypatch, lambda request: batch([EVENT]))
    stop = threading.Event()

    def unavailable():
        raise RuntimeError("websocket unavailable")

    monkeypatch.setattr("itd_bot._websocket._require_websocket", unavailable)
    with bot:
        if raises:
            with pytest.raises(RuntimeError, match="websocket unavailable"):
                bot.poll(0, lambda event: stop.set(), websocket=option, source=source)
        else:
            bot.poll(0, lambda event: stop.set(), stop=stop)
            assert stop.is_set()


def test_failed_automatic_socket_leaves_http_processing_active(monkeypatch):
    attempted, stop = threading.Event(), threading.Event()

    def answer(request):
        assert attempted.wait(3)
        return batch([EVENT])

    bot, _ = owned_bot(monkeypatch, answer)

    def unavailable(bot, token, *, stop, on_connect=None):
        attempted.set()
        raise OSError("fictional socket failure")

    monkeypatch.setattr("itd_bot._websocket._require_websocket", lambda: None)
    monkeypatch.setattr("itd_bot._websocket._websocket_events_once", unavailable)
    with bot:
        bot.poll(0, lambda event: stop.set(), stop=stop)
    assert stop.is_set()


@pytest.mark.parametrize("stopped", [False, True])
def test_custom_origin_and_stopped_poll_do_not_open_automatic_socket(
    monkeypatch, stopped
):
    requests, starts = [], []
    stop = threading.Event()
    if stopped:
        stop.set()
    bot, _ = owned_bot(
        monkeypatch,
        lambda request: requests.append(True) or batch([EVENT]),
        base_url="https://xn--d1ah4a.com" if stopped else "https://example.test",
    )
    monkeypatch.setattr(
        "itd_bot._websocket._websocket_wakeups",
        lambda *args, **kwargs: starts.append(True),
    )
    with bot:
        bot.poll(0, lambda event: stop.set(), stop=stop)
    assert not starts and bool(requests) != stopped


@pytest.mark.parametrize("kind", ["new_message", "future_event"])
def test_typing_and_presence_do_not_waste_http_poll_budget(monkeypatch, kind):
    wake, stop = threading.Event(), threading.Event()
    client = httpx.Client(transport=httpx.MockTransport(lambda request: batch()))
    bot = Bot("FICTIONAL_TOKEN", client=client)

    def frames(bot, token, *, stop, on_connect=None):
        yield {"type": "typing"}
        yield {"type": "presence"}
        assert not wake.is_set()
        yield {"type": kind}
        assert wake.is_set()
        stop.set()

    monkeypatch.setattr("itd_bot._websocket._websocket_events_once", frames)
    with client, bot:
        from itd_bot._websocket import _websocket_wakeups

        _websocket_wakeups(
            bot._transport, wake, stop, refresh_auth=False, events=bot.websocket_events
        )
