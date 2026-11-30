from __future__ import annotations

import threading
from contextlib import contextmanager

import httpx
import pytest
from helpers import Transport

from itd_bot import Dispatcher, ErrorAction, ProtocolError


def event(seq, chat="a", message_id=None):
    return {
        "type": "new_message",
        "event_seq": seq,
        "chat_id": chat,
        "message": {
            "message_id": message_id or str(seq),
            "sender_id": "other",
            "text": "hello",
        },
    }


def response(events=(), seq=0, **fields):
    return httpx.Response(
        200,
        json={
            "events": list(events),
            "next_event_seq": seq,
            "reset_required": False,
            **fields,
        },
    )


def polling_bot(*script):
    transport = Transport(
        *script, default=lambda request: response(seq=int(request.url.params["since"]))
    )
    return transport, transport.bot(get_retries=0)


@contextmanager
def running(bot, handler, *, stop=None, **kwargs):
    stop = stop or threading.Event()
    failures = []

    def poll():
        try:
            bot.poll(
                0,
                handler,
                chat_queues=True,
                workers=3,
                interval=0.01,
                stop=stop,
                **kwargs,
            )
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=poll, daemon=True)
    thread.start()
    try:
        yield stop, thread, failures
    finally:
        stop.set()
        thread.join(3)
        assert not thread.is_alive(), "poll did not stop"


def test_slow_chat_does_not_block_another_chat_from_the_next_batch():
    started, release, fast = threading.Event(), threading.Event(), threading.Event()
    checkpoints = []

    def second(request):
        assert started.wait(2)
        return response([event(2, "b")], 2)

    transport, bot = polling_bot(response([event(1)], 1), second)

    def handle(item):
        if item["chat_id"] == "a":
            started.set()
            assert release.wait(2)
        else:
            fast.set()

    with running(bot, handle, on_checkpoint=checkpoints.append) as (
        stop,
        thread,
        failures,
    ):
        try:
            assert fast.wait(2)
            assert not release.is_set() and checkpoints == []
            assert [r.url.params["since"] for r in transport.requests[:2]] == ["0", "1"]
        finally:
            release.set()
            stop.set()
        thread.join(2)
        assert not failures and checkpoints[-1] == 2


def test_watermark_stops_before_a_gap_and_uses_event_seq_not_list_position():
    middle, release, last, prefix = [threading.Event() for _ in range(4)]
    checkpoints, callback_threads = [], []
    _, bot = polling_bot(response([event(1), event(3, "b"), event(7, "c")], 9))

    def handle(item):
        if item["event_seq"] == 3:
            middle.set()
            assert release.wait(2)
        if item["event_seq"] == 7:
            last.set()

    def checkpoint(cursor):
        callback_threads.append(threading.get_ident())
        checkpoints.append(cursor)
        if cursor == 1:
            prefix.set()

    with running(bot, handle, on_checkpoint=checkpoint) as (stop, thread, failures):
        try:
            assert middle.wait(2) and last.wait(2) and prefix.wait(2)
            assert checkpoints == [1]
        finally:
            release.set()
            stop.set()
        thread.join(2)
        assert not failures and checkpoints[-1] == 9
        assert set(callback_threads) == {thread.ident}


def test_full_chat_queue_pauses_fetching_without_dropping_events():
    started, release, second_fetched = [threading.Event() for _ in range(3)]
    seen, checkpoints = [], []

    def first(request):
        return response([event(1), event(2), event(3)], 3)

    def later(request):
        second_fetched.set()
        return response(seq=3)

    transport, bot = polling_bot(first, later)

    def handle(item):
        if item["event_seq"] == 1:
            started.set()
            assert release.wait(2)
        seen.append(item["event_seq"])

    with running(bot, handle, chat_queue_size=1, on_checkpoint=checkpoints.append) as (
        stop,
        thread,
        failures,
    ):
        try:
            assert started.wait(2)
            assert not second_fetched.wait(0.05)
            assert len(transport.requests) == 1 and checkpoints == []
        finally:
            stop.set()
            release.set()
        thread.join(2)
        assert not failures and seen == [1, 2, 3] and checkpoints[-1] == 3


def test_stop_error_does_not_checkpoint_the_failed_or_following_event():
    failure = RuntimeError("fictional failure")
    _, bot = polling_bot(response([event(1), event(2)], 2))
    seen, checkpoints = [], []

    def handle(item):
        seen.append(item["event_seq"])
        raise failure

    with running(
        bot,
        handle,
        on_error=lambda exc, item: ErrorAction.STOP,
        on_checkpoint=checkpoints.append,
    ) as (_, thread, failures):
        thread.join(3)
        assert not thread.is_alive(), "STOP did not stop polling"
        assert failures == [failure]
    assert seen == [1] and checkpoints == []


@pytest.mark.parametrize("bad", [None, True, "1", -1, 0, 2.5])
def test_missing_or_invalid_event_sequence_is_rejected_before_handlers(bad):
    item = event(1)
    if bad is None:
        del item["event_seq"]
    else:
        item["event_seq"] = bad
    transport, bot = polling_bot(response([event(1), item], 2))
    seen = []
    with pytest.raises(ProtocolError, match="per-event event_seq"):
        bot.poll(0, seen.append, chat_queues=True)
    assert seen == [] and len(transport.requests) == 1


@pytest.mark.parametrize("sequences", [[2, 1], [1, 1], [1, 3]])
def test_out_of_order_duplicate_or_out_of_batch_sequence_is_rejected(sequences):
    _, bot = polling_bot(response([event(seq) for seq in sequences], 2))
    seen = []
    with pytest.raises(ProtocolError):
        bot.poll(0, seen.append, chat_queues=True)
    assert seen == []


def test_mark_read_failure_refetches_from_watermark_and_dedup_skips_completed_messages(
    monkeypatch,
):
    stop = threading.Event()
    calls, handled, checkpoints = [], [], []
    failed = threading.Event()
    combined = {
        "type": "new_messages",
        "chat_id": "a",
        "event_seq": 1,
        "messages": [event(1)["message"], event(2)["message"]],
    }

    def answer(request):
        if request.method == "GET":
            cursor = int(request.url.params["since"])
            calls.append(cursor)
            return response(seq=1) if cursor == 1 else response([combined], 1)
        if request.url.path.endswith("/read"):
            import json

            message_id = json.loads(request.content)["last_read_message"]
            if message_id == "2" and not failed.is_set():
                failed.set()
                return httpx.Response(503, json={})
            return httpx.Response(200, json={})
        raise AssertionError("unexpected route")

    transport = Transport(default=answer)
    bot = transport.bot(get_retries=0)
    router = Dispatcher(bot, self_user_id="self", auto_typing=False)

    @router.message()
    def handle(ctx):
        handled.append(ctx.message_id)
        if ctx.message_id == "2":
            stop.set()

    monkeypatch.setattr("itd_bot.chat_queues.pause", lambda stopped, delay: False)
    with running(
        bot,
        router.handle,
        stop=stop,
        chat_queue_size=1,
        on_checkpoint=checkpoints.append,
    ) as (_, thread, failures):
        thread.join(3)
        assert not thread.is_alive(), "failed read was not redelivered"
        assert not failures
    assert handled == ["1", "2"] and calls.count(0) == 2
    assert checkpoints[-1] == 1


def test_checkpoint_failure_propagates_without_advancing_again():
    failure = OSError("fictional storage failure")
    _, bot = polling_bot(response([event(1)], 1))
    calls = []

    def checkpoint(cursor):
        calls.append(cursor)
        raise failure

    with pytest.raises(OSError) as caught:
        bot.poll(
            0,
            lambda item: None,
            chat_queues=True,
            on_checkpoint=checkpoint,
            interval=0.001,
        )
    assert caught.value is failure and calls == [1]
