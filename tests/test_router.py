from __future__ import annotations

import copy
import json
import re
import threading

import httpx
import pytest
from helpers import Transport

from itd_bot import (
    CommandContext,
    EntityType,
    ErrorAction,
    EventContext,
    MessageContext,
    Router,
    filters,
    message_stickers,
)


def event(number=1, *, chat="chat-1", sender="user-1", text="hello"):
    return {
        "type": "new_message",
        "event_seq": number,
        "chat_id": chat,
        "message": {"message_id": str(number), "sender_id": sender, "text": text},
    }


def make(**options):
    transport = Transport(default=httpx.Response(200, json={"message_id": "sent-1"}))
    settings = {"auto_typing": False, "read_mode": "off", **options}
    return Router(transport.bot(), self_user_id="self", **settings), transport


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("first", ["priority"]),
        ("all", ["priority", "one", "child", "last"]),
    ],
)
def test_first_and_all_are_explicit_and_order_is_stable(mode, expected):
    root, _ = make(match=mode)
    child = Router()
    seen = []
    root.message()(lambda ctx: seen.append("one"))
    child.message()(lambda ctx: seen.append("child"))
    root.include_router(child)
    root.message()(lambda ctx: seen.append("last"))
    root.message(order=-1)(lambda ctx: seen.append("priority"))
    root.handle(event())
    assert seen == expected


def test_filters_combine_short_circuit_and_preserve_command_context():
    root, _ = make()
    seen, calls = [], []
    condition = (
        filters.command("/START") & filters.chat("chat-1") & ~filters.user("blocked")
    )
    root.message(condition)(lambda ctx: seen.append((type(ctx), ctx.command, ctx.args)))
    root.message(filters.text("fallback") | filters.regex(re.compile("^he.+o$")))(
        lambda ctx: seen.append(type(ctx))
    )
    root.message(
        filters.text("no"), lambda ctx: calls.append(ctx) or True, filters.text("never")
    )(lambda ctx: pytest.fail("unmatched"))
    root.handle(event(text="/start  value "))
    root.handle(event(2, text="hello"))
    root.handle(event(3, text="fallback"))
    root.handle(event(4, text="unmatched"))
    assert seen == [(CommandContext, "start", "value"), MessageContext, MessageContext]
    assert calls == []


@pytest.mark.parametrize(
    "text,expected",
    [
        ("!go value", "value"),
        ("!GO@SiteBot  words  ", "words"),
        ("!go@other value", None),
        ("!gone", None),
        ("before !go", None),
        (None, None),
        (17, None),
    ],
)
def test_command_prefix_target_and_non_text_values(text, expected):
    root, _ = make(username="@SiteBot")
    seen = []
    root.message(filters.command("go", prefix="!"))(lambda ctx: seen.append(ctx.args))
    root.handle(event(text=text))
    assert seen == ([] if expected is None else [expected])


def test_middleware_nests_and_handler_stop_survives_a_missing_return():
    root, _ = make(match="all")
    child, grandchild = Router(), Router()
    trace = []

    def wrap(name):
        def middleware(next_handler, ctx):
            trace.append(name + " before")
            try:
                next_handler(ctx)
            finally:
                trace.append(name + " after")

        return middleware

    root.middleware(wrap("root"))
    child.middleware(wrap("child"))
    grandchild.middleware(wrap("grandchild"))
    child.include_router(grandchild)
    root.include_router(child)

    @grandchild.message()
    def first(ctx):
        trace.append("handler")
        return Router.STOP

    root.message()(lambda ctx: pytest.fail("STOP was swallowed"))
    root.handle(event())
    assert trace == [
        "root before",
        "child before",
        "grandchild before",
        "handler",
        "grandchild after",
        "child after",
        "root after",
    ]


def test_next_handler_cannot_accidentally_execute_a_write_twice():
    root, transport = make()

    def middleware(next_handler, ctx):
        next_handler(ctx)
        next_handler(ctx)

    root.middleware(middleware)
    root.message()(lambda ctx: ctx.reply("fictional reply"))
    with pytest.raises(RuntimeError, match="at most once"):
        root.handle(event())
    assert len(transport.requests) == 1


def test_failure_releases_claim_and_middleware_finally_runs():
    root, _ = make()
    trace = []

    def middleware(next_handler, ctx):
        try:
            return next_handler(ctx)
        finally:
            trace.append("finally")

    root.middleware(middleware)

    @root.message()
    def fail_once(ctx):
        if not trace:
            raise RuntimeError("fictional failure")
        trace.append("handled")

    with pytest.raises(RuntimeError):
        root.handle(event())
    root.handle(event())
    assert trace == ["finally", "handled", "finally"]


def test_invalid_graphs_and_bound_children_are_rejected():
    first, second = Router(), Router()
    first.include_router(second)
    with pytest.raises(ValueError, match="cycle"):
        second.include_router(first)
    with pytest.raises(ValueError, match="cycle"):
        first.include_router(first)
    with pytest.raises(ValueError, match="already"):
        first.include_router(second)
    root, _ = make()
    with pytest.raises(ValueError, match="unbound"):
        first.include_router(root)
    with pytest.raises(TypeError):
        first.include_router("wrong")
    with pytest.raises(ValueError, match="bound"):
        second.handle(event())
    with Router() as child:
        child.close()


def test_async_callbacks_are_rejected_before_they_can_be_called():
    async def function(ctx):
        return True

    async def generator(ctx):
        yield True

    class AsyncCall:
        async def __call__(self, ctx):
            return True

    class AsyncGenerator:
        async def __call__(self, ctx):
            yield True

    for callback in [function, generator, AsyncCall(), AsyncGenerator()]:
        with pytest.raises(TypeError, match="synchronous"):
            filters.predicate(callback)
        with pytest.raises(TypeError, match="synchronous"):
            Router().message()(callback)


@pytest.mark.parametrize(
    "override,target", [({}, "SiteBot"), ({"username": "custom"}, "custom")]
)
def test_from_bot_uses_profile_and_explicit_username_override(override, target):
    transport = Transport(
        httpx.Response(200, json={"id": "self", "username": "SiteBot"})
    )
    with Router.from_bot(
        transport.bot(), read_mode="off", auto_typing=False, **override
    ) as root:
        seen = []
        root.message(filters.command("start"))(lambda ctx: seen.append(ctx.command))
        root.handle(event(text="/start@" + target))
        assert seen == ["start"]
    assert transport.paths == ["/api/users/me"]


@pytest.mark.parametrize("queued", [False, True])
def test_polling_batch_reads_checkpoint_and_error_hook_keep_existing_contract(queued):
    stop, checkpoints, handled, failures = threading.Event(), [], [], []
    items = [event(1), event(2)]

    def answer(request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "events": items if request.url.params["since"] == "0" else [],
                    "next_event_seq": 2,
                    "reset_required": False,
                },
            )
        return httpx.Response(200, json={})

    transport = Transport(default=answer)
    root = Router(
        transport.bot(), self_user_id="self", auto_typing=False, read_mode="batch"
    )

    @root.on_error()
    def error(exc, raw):
        failures.append(raw["event_seq"])
        return ErrorAction.SKIP

    @root.message()
    def handle(ctx):
        handled.append(ctx.message_id)
        if ctx.message_id == "1":
            raise RuntimeError("fictional failure")
        stop.set()

    root.run_polling(
        0,
        handle_signals=False,
        stop=stop,
        chat_queues=queued,
        interval=0.001,
        on_checkpoint=checkpoints.append,
    )
    assert handled == ["1", "2"] and failures == [1] and checkpoints[-1] == 2
    reads = [
        json.loads(r.content)
        for r in transport.requests
        if r.url.path.endswith("/read")
    ]
    assert reads == [{"last_read_message": "2"}]


def sticker_message(entity):
    return {
        "message_id": "message-1",
        "sender_id": "user-1",
        "text": None,
        "entities": [entity],
        "future": {"kept": True},
    }


@pytest.mark.parametrize(
    "entity",
    [
        {"type": "sticker", "sticker_id": "fictional"},
        {"type": EntityType.STICKER, "sticker_id": ""},
        {"type": "sticker"},
        {"type": "sticker", "sticker_id": 17},
        {"type": "sticker", "sticker_id": "x" * 65, "future": {"nested": [1]}},
    ],
)
def test_helper_selects_original_dict_without_validating_ids(entity):
    raw = sticker_message(entity)
    original = copy.deepcopy(raw)
    result = message_stickers(raw)
    assert result == [entity] and result[0] is entity
    assert raw == original and result is not raw["entities"]


def test_sticker_filter_combines_and_ignores_non_message_events():
    bot = Transport().bot()
    router = Router(bot, self_user_id="self", read_mode="off", auto_typing=False)
    seen = []
    router.message(
        filters.sticker() & filters.chat("chat-1") & ~filters.user("blocked")
    )(seen.append)
    raw = {
        "type": "new_message",
        "chat_id": "chat-1",
        "message": sticker_message({"type": "sticker", "future": True}),
    }
    router.handle(raw)
    assert len(seen) == 1 and seen[0].event is raw
    assert not filters.sticker()(
        EventContext(bot, {"type": "presence", "chat_id": "chat-1"})
    )
    assert not filters.sticker()(
        MessageContext(bot, {"chat_id": "chat-1"}, {"text": "hello"})
    )
