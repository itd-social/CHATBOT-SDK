from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from helpers import BASE, FAR_FUTURE, Transport, jwt, patch_os

import itd_bot.dispatcher as dispatcher_module
from itd_bot import (
    Bot,
    Dispatcher,
    EventContext,
    ProtocolError,
)


def test_command_routing_and_self_filter():
    replies = []

    def handler(req):
        if req.url.path.endswith(("/read", "/action")):
            return httpx.Response(204)
        replies.append(json.loads(req.content))
        return httpx.Response(200, json={"message_id": "sent"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot("token", base_url="https://example.test", client=client)
        router = Dispatcher(bot, self_user_id="self", username="mybot")
        seen = []

        @router.command("/start")
        def start(ctx):
            seen.append(ctx.args)
            ctx.reply("Hi")

        def event(text, sender="other", message_id="m"):
            return {
                "type": "new_message",
                "chat_id": "chat",
                "message": {
                    "message_id": message_id,
                    "sender_id": sender,
                    "text": text,
                },
            }

        router.handle(event("/start hello world"))
        router.handle(event("/start@mybot arg", message_id="m-2"))
        router.handle(event("/start@someone_else", message_id="m-3"))
        router.handle(event("/start", "self", message_id="m-4"))
        router.handle(event("/startx", message_id="m-5"))
        assert seen == ["hello world", "arg"]
        assert len(replies) == 2 and replies[0]["reply_to_id"] == "m"


USER = "user-me"


CHAT = "chat-1"


class FakeBot:
    """Records what the dispatcher asks the bot to do; no HTTP involved."""

    base_url = BASE

    def __init__(self, chats=None):
        self.chats = chats
        self.chats_error = None
        self.chat_calls = []
        self.marked = []
        self.actions = []
        self.mark_error = None
        self.action_error = None
        self.polls = []
        self.on_poll = None

    def mark_read(self, chat_id, message_id):
        if self.mark_error is not None:
            raise self.mark_error
        self.marked.append((chat_id, message_id))

    def send_action(self, chat_id, action):
        if self.action_error is not None:
            raise self.action_error
        self.actions.append((chat_id, action))

    def get_chats(self, *, limit=None):
        self.chat_calls.append(limit)
        if self.chats_error is not None:
            raise self.chats_error
        return self.chats

    def poll(self, since, handler, **kwargs):
        self.polls.append((since, handler, kwargs))
        if self.on_poll is not None:
            self.on_poll(since, kwargs)


def make(bot=None, **kwargs):
    kwargs.setdefault("auto_typing", False)
    kwargs.setdefault("read_mode", "off")
    return Dispatcher(bot or FakeBot(), self_user_id=USER, **kwargs)


def message_event(**changes):
    message = {"message_id": "msg-1", "sender_id": "someone-else", "text": "hello"}
    message.update(changes)
    return {"type": "new_message", "chat_id": CHAT, "message": message}


def recorder():
    calls = []

    def handler(*args):
        calls.append(args)

    return calls, handler


def test_message_refuses_to_replace_a_legacy_handler():
    dispatcher = make()
    with pytest.warns(DeprecationWarning, match=r"message\(\)"):
        dispatcher.on_message(lambda event, message: None)
    with pytest.raises(ValueError, match="message handler already registered"):
        dispatcher.message()(lambda context: None)


@pytest.mark.parametrize(
    ("register", "types"),
    [
        (lambda d: d.edited(), ["message_edited"]),
        (lambda d: d.deleted(), ["message_deleted", "messages_deleted"]),
        (lambda d: d.reaction(), ["message_reaction", "message_reactions"]),
    ],
    ids=["edited", "deleted", "reaction"],
)
def test_decorated_event_handlers_receive_an_event_context(register, types):
    bot = FakeBot()
    dispatcher = make(bot)
    calls, handler = recorder()
    register(dispatcher)(handler)
    for event_type in types:
        dispatcher.handle({"type": event_type, "chat_id": CHAT, "message_id": "m-1"})
    assert len(calls) == len(types)
    for (context,), event_type in zip(calls, types, strict=True):
        assert isinstance(context, EventContext) and context.bot is bot
        assert (context.chat_id, context.message_id) == (CHAT, "m-1")
        assert context.event["type"] == event_type
    assert bot.marked == []


def test_own_messages_are_skipped_even_when_they_are_malformed():
    bot = FakeBot()
    dispatcher = make(bot, read_mode="blocking")
    calls, handler = recorder()
    dispatcher.message()(handler)
    own = {"sender_id": USER}
    dispatcher.handle({"type": "new_message", "chat_id": CHAT, "message": own})
    dispatcher.handle(message_event(sender_id=USER))
    assert bot.marked == [] and calls == []


def test_failed_background_read_mark_is_logged_and_later_marks_still_work(caplog):
    bot = FakeBot()
    bot.mark_error = RuntimeError("token=fictional-secret text=private-words")
    dispatcher = make(bot, read_mode="background")
    calls, handler = recorder()
    dispatcher.message()(handler)
    with caplog.at_level(logging.WARNING, logger="itd_bot.dispatcher"):
        dispatcher.handle(message_event(message_id="m-1"))
        dispatcher.close()
    assert len(calls) == 1 and bot.marked == []
    assert "Could not mark message as read: RuntimeError" in caplog.text
    assert "fictional-secret" not in caplog.text and "private-words" not in caplog.text

    bot.mark_error = None
    dispatcher.handle(message_event(message_id="m-2"))
    dispatcher.close()
    dispatcher.close()
    assert bot.marked == [(CHAT, "m-2")]


def state(**changes):
    return {"version": 1, "user_id": USER, "base_url": BASE, "cursor": 5, **changes}


def write_state(path, **changes):
    path.write_text(json.dumps(state(**changes)), encoding="utf-8")


def read_state(path):
    return json.loads(path.read_text(encoding="utf-8"))


def files(directory):
    return sorted(p.name for p in directory.iterdir())


def disk_full(*args, **kwargs):
    raise OSError("disk full")


@pytest.mark.parametrize(
    "changes",
    [
        {"user_id": "someone-else"},
        {"user_id": None},
        {"base_url": "https://other.test"},
        {"version": 2},
        {"version": None},
    ],
    ids=["other-account", "no-account", "other-site", "other-version", "no-version"],
)
def test_state_of_another_account_or_site_is_refused_and_not_rewritten(
    tmp_path, changes
):
    path = tmp_path / "state.json"
    write_state(path, **changes)
    before = path.read_bytes()
    bot = FakeBot()
    with pytest.raises(ProtocolError, match="another account"):
        make(bot).run_polling(state_path=path)
    assert path.read_bytes() == before and bot.polls == []


def test_checkpoint_save_failure_keeps_the_old_cursor_and_removes_the_temp_file(
    tmp_path, monkeypatch
):
    path = tmp_path / "state.json"
    bot = FakeBot()

    def checkpoint(cursor, kwargs):
        patch_os(monkeypatch, dispatcher_module, replace=disk_full)
        kwargs["on_checkpoint"](9)

    bot.on_poll = checkpoint
    with pytest.raises(OSError, match="disk full"):
        make(bot).run_polling(3, state_path=path)
    assert read_state(path)["cursor"] == 3
    assert files(tmp_path) == ["state.json"]


def incoming_message(message_id="m-1", chat_id="chat-1", **changes):
    message = {"message_id": message_id, "sender_id": "other", "text": "hello"}
    message.update(changes)
    return {"type": "new_message", "chat_id": chat_id, "message": message}


def router(bot, **kwargs):
    kwargs.setdefault("read_mode", "off")
    kwargs.setdefault("auto_typing", False)
    kwargs.setdefault("self_user_id", "self")
    return Dispatcher(bot, **kwargs)


@pytest.fixture
def bot():
    transport = Transport(default=httpx.Response(204))
    with transport.client() as client:
        yield Bot("fictional-token", base_url=BASE, client=client)


@pytest.mark.parametrize("deduplicate", [True, False])
def test_duplicate_success_is_skipped_by_default_and_can_be_disabled(bot, deduplicate):
    current = router(bot, deduplicate=deduplicate)
    seen = []
    current.message()(lambda ctx: seen.append(ctx.message_id))
    current.handle(incoming_message())
    current.handle(incoming_message())
    assert seen == (["m-1"] if deduplicate else ["m-1", "m-1"])


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_failed_handler_releases_claim_and_can_be_retried(bot, failure):
    current = router(bot)
    seen = []

    @current.message()
    def handle(ctx):
        seen.append(ctx.message_id)
        if len(seen) == 1:
            raise failure("fictional failure")

    with pytest.raises(failure):
        current.handle(incoming_message())
    current.handle(incoming_message())
    current.handle(incoming_message())
    assert seen == ["m-1", "m-1"]


def test_same_inflight_message_waits_while_another_chat_can_run(bot):
    current = router(bot)
    started, release, duplicate_started, other_done = (
        threading.Event() for _ in range(4)
    )
    seen = []
    lock = threading.Lock()

    @current.message()
    def handle(ctx):
        if ctx.chat_id == "chat-1":
            started.set()
            assert release.wait(5)
        with lock:
            seen.append(ctx.chat_id)
        if ctx.chat_id == "chat-2":
            other_done.set()

    def duplicate():
        duplicate_started.set()
        current.handle(incoming_message())

    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(current.handle, incoming_message())
        try:
            assert started.wait(2)
            second = pool.submit(duplicate)
            assert duplicate_started.wait(2)
            other = pool.submit(current.handle, incoming_message(chat_id="chat-2"))
            assert other_done.wait(2)
            assert not second.done()
        finally:
            release.set()
        first.result(timeout=2)
        second.result(timeout=2)
        other.result(timeout=2)
    assert seen == ["chat-2", "chat-1"]


def message(seq, chat="a", message_id=None, sender="other"):
    return {
        "type": "new_message",
        "event_seq": seq,
        "chat_id": chat,
        "message": {
            "message_id": message_id or str(seq),
            "sender_id": sender,
            "text": "hello",
        },
    }


def batch(events, cursor):
    return httpx.Response(
        200, json={"events": events, "next_event_seq": cursor, "reset_required": False}
    )


def setup(pages, *, mode="batch", read=None, stop_on_empty=False, **bot_kwargs):
    stop, trace, lock = threading.Event(), [], threading.Lock()
    by_cursor = {}
    cursor = 0
    for events, end in pages:
        by_cursor[cursor] = (events, end)
        cursor = end

    def answer(request):
        if request.url.path.endswith("/updates"):
            since = int(request.url.params["since"])
            if since in by_cursor:
                return batch(*by_cursor[since])
            for events, end in by_cursor.values():
                if end > since:
                    return batch(
                        [item for item in events if item.get("event_seq", 0) > since],
                        end,
                    )
            if stop_on_empty:
                stop.set()
            return batch([], since)
        if request.url.path.endswith("/read"):
            chat = request.url.path.split("/")[-2]
            target = json.loads(request.content)["last_read_message"]
            with lock:
                trace.append(("read", chat, target))
            return (
                read(request, chat, target)
                if read is not None
                else httpx.Response(200, json={})
            )
        if request.url.path.endswith("/auth/refresh"):
            return httpx.Response(
                200, json={"accessToken": jwt("self", FAR_FUTURE + 60)}
            )
        raise AssertionError("unexpected route")

    transport = Transport(default=answer)
    bot = transport.bot(**bot_kwargs)
    router = Dispatcher(bot, self_user_id="self", auto_typing=False, read_mode=mode)
    return router, transport, stop, trace


def run(router, stop, trace, count, *, queued=False, workers=1, hook=None, **options):
    seen, lock = [], threading.Lock()

    @router.message()
    def handle(ctx):
        if hook is not None:
            hook(ctx)
        with lock:
            seen.append(ctx.message_id)
            trace.append(("handler", ctx.chat_id, ctx.message_id))
            if len(seen) == count:
                stop.set()

    router.run_polling(
        0,
        handle_signals=False,
        stop=stop,
        interval=0.001,
        workers=workers,
        chat_queues=queued,
        **options,
    )
    return seen


@pytest.mark.parametrize("queued,workers", [(False, 1), (False, 3), (True, 3)])
def test_one_read_per_chat_per_packet_before_the_first_handler(queued, workers):
    items = [message(1, message_id="z"), message(2, "b"), message(3, message_id="a")]
    router, transport, stop, trace = setup([(items, 3)])
    assert sorted(run(router, stop, trace, 3, queued=queued, workers=workers)) == [
        "2",
        "a",
        "z",
    ]
    reads = [item for item in trace if item[0] == "read"]
    assert sorted(reads) == [("read", "a", "a"), ("read", "b", "2")]
    for chat in ("a", "b"):
        assert trace.index(next(item for item in reads if item[1] == chat)) < next(
            n for n, item in enumerate(trace) if item[:2] == ("handler", chat)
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


def update_batch(events, seq):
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


def blocking_router(monkeypatch, bot):
    monkeypatch.setattr(bot, "get_chats", lambda **kwargs: {"event_seq": 5})
    return Dispatcher(bot, self_user_id="self", auto_typing=False, read_mode="blocking")


def test_transient_read_mark_failure_fetches_the_batch_again(
    monkeypatch, sleeps, caplog
):
    bot = Transport().bot()
    cursors = feed(
        monkeypatch,
        bot,
        [
            update_batch([new_message("a", 1), new_message("a", 2)], 2),
            update_batch([new_message("a", 1), new_message("a", 2)], 2),
        ],
    )
    marks, handled, checkpoints = [], [], []

    def mark_read(chat_id, message_id):
        marks.append(message_id)
        if len(marks) == 2:
            raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(bot, "mark_read", mark_read)
    router = blocking_router(monkeypatch, bot)
    router.message()(lambda ctx: handled.append(ctx.message["message_id"]))
    with caplog.at_level(logging.WARNING, logger="itd_bot"), pytest.raises(Stop):
        bot.poll(0, router.handle, on_checkpoint=checkpoints.append)
    # The same cursor was asked for again and nothing was lost or checkpointed early.
    assert cursors == [0, 0, 2]
    assert handled == ["1", "2"] and checkpoints == [2]
    assert marks == ["1", "2", "2"]
    assert sleeps == [1.0]
    assert "Read mark failed" in caplog.text and "private-text" not in caplog.text
    bot.close()


def test_repeated_on_message_keeps_the_first_handler():
    dispatcher = router(Transport().bot())
    seen = []

    def first(event, message):
        seen.append(message["message_id"])

    def second(event, message):
        pytest.fail("the original handler was replaced")

    with pytest.warns(DeprecationWarning):
        assert dispatcher.on_message(first) is first
    with pytest.raises(ValueError, match="^message handler already registered$"):
        dispatcher.on_message(second)
    dispatcher.handle(incoming_message())
    assert seen == ["m-1"]
