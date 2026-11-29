from __future__ import annotations

import json
import math
import queue
import threading
import time

import httpx
import pytest

from itd_bot import APIError, Bot, ChatAction, RateLimitError

OTHERS = [a for a in ChatAction if not a.value.startswith("upload_")]


class Recorder:
    """MockTransport handler that records /action bodies; fail_after makes 429."""

    def __init__(self, fail_after=None, status=429, headers=None):
        self.bodies = queue.Queue()
        self.all = []
        self.fail_after = fail_after
        self.status = status
        self.headers = headers or {"Retry-After": "30"}

    def __call__(self, request):
        assert request.url.path.endswith("/action")
        body = json.loads(request.content)
        self.all.append(body)
        self.bodies.put(body)
        if self.fail_after is not None and len(self.all) > self.fail_after:
            return httpx.Response(self.status, headers=self.headers)
        return httpx.Response(204)

    def next(self):
        return self.bodies.get(timeout=2)


class Ticker:
    """Deterministic replacement for Event.wait: one release per background tick."""

    def __init__(self):
        self.timeouts = []
        self._ticks = threading.Semaphore(0)

    def wait(self, stop, timeout):
        self.timeouts.append(timeout)
        while not stop.is_set():
            if self._ticks.acquire(timeout=0.005):
                return False
        return True

    def tick(self):
        self._ticks.release()


@pytest.fixture
def make_bot():
    clients = []

    def make(handler, token="token", **kwargs):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        clients.append(client)
        return Bot(token, base_url="https://example.test", client=client, **kwargs)

    yield make
    for client in clients:
        client.close()


def chat_action_threads():
    return [t for t in threading.enumerate() if t.name == "itd-chat-action"]


@pytest.mark.parametrize("action", list(ChatAction))
def test_every_chat_action_and_its_string_send_the_same_body(make_bot, action):
    rec = Recorder()
    bot = make_bot(rec)
    bot.send_action("c", action)
    bot.send_action("c", action.value)
    assert rec.all == [{"type": action.value}] * 2
    assert type(rec.all[0]["type"]) is str


@pytest.mark.parametrize(
    "progress",
    [-0.1, 1.2, math.nan, math.inf, -math.inf, True, False, "0.5", [0.5], 2, -1],
)
def test_invalid_progress_is_rejected_before_request(make_bot, progress):
    rec = Recorder()
    bot = make_bot(rec)
    with pytest.raises(ValueError):
        bot.send_action("c", ChatAction.UPLOAD_VIDEO, progress=progress)
    assert rec.all == []


@pytest.mark.parametrize("action", [*OTHERS, "custom"])
def test_progress_for_non_upload_actions_is_rejected(make_bot, action):
    rec = Recorder()
    bot = make_bot(rec)
    for progress in (0, 0.5):
        with pytest.raises(ValueError):
            bot.send_action("c", action, progress=progress)
    assert rec.all == []


def test_chat_action_sends_first_request_immediately_and_repeats_on_interval(make_bot):
    rec, ticker = Recorder(), Ticker()
    bot = make_bot(rec)
    handle = bot.chat_action("c", ChatAction.UPLOAD_VIDEO, interval=2.5, progress=0.1)
    handle._wait = ticker.wait
    with handle as same:
        assert same is handle
        assert rec.next() == {"type": "upload_video", "progress": 0.1}
        ticker.tick()
        assert rec.next() == {"type": "upload_video", "progress": 0.1}
        ticker.tick()
        assert rec.next() == {"type": "upload_video", "progress": 0.1}
    assert ticker.timeouts[:2] == [2.5, 2.5]
    assert handle.error is None
    assert chat_action_threads() == []


def test_rate_limit_in_background_stops_loop_and_is_kept_in_error(make_bot):
    rec, ticker = Recorder(fail_after=1), Ticker()
    handle = make_bot(rec).chat_action("c")
    handle._wait = ticker.wait
    with handle:
        rec.next()
        ticker.tick()
        rec.next()
        deadline = time.monotonic() + 2
        while handle.error is None and time.monotonic() < deadline:
            time.sleep(0.005)
        assert isinstance(handle.error, RateLimitError)
        assert not handle._thread.is_alive()
        ticker.tick()
        time.sleep(0.05)
    assert len(rec.all) == 2
    assert isinstance(handle.error, RateLimitError)


def test_401_in_enter_raises_and_no_thread_is_started(make_bot):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(401, json={"error": "bad token"})

    handle = make_bot(handler).chat_action("c")
    with pytest.raises(APIError):
        with handle:
            raise AssertionError("body must not run")
    assert len(calls) == 1 and handle._thread is None
    assert chat_action_threads() == []
