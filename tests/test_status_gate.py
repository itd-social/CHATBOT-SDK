"""A typing status must never reach the chat after the answer it precedes."""

from __future__ import annotations

import gc
import threading

import httpx
import pytest
from helpers import Clock, Transport

from itd_bot import Dispatcher
from itd_bot._status_gate import _StatusGate, _StatusGates

CHAT = "chat-1"


def attempt_recorder(delay=4.0):
    calls = []

    def attempt():
        calls.append("status")
        return delay

    return calls, attempt


def command_event(text):
    message = {"message_id": "msg-1", "sender_id": "someone-else", "text": text}
    return {"type": "new_message", "chat_id": CHAT, "message": message}


def test_message_waits_for_a_status_request_in_flight():
    gate = _StatusGate(quiet=0)
    order = []
    started, release = threading.Event(), threading.Event()

    def slow_status():
        order.append("status-start")
        started.set()
        assert release.wait(5)
        order.append("status-end")
        return 4.0

    worker = threading.Thread(target=gate.run, args=(slow_status,))
    worker.start()
    assert started.wait(5)
    threading.Timer(0.1, release.set).start()
    with gate.message():
        order.append("message")
    worker.join(5)
    assert order == ["status-start", "status-end", "message"]


def test_status_is_skipped_while_a_message_is_being_sent():
    gate = _StatusGate(quiet=0)
    calls, attempt = attempt_recorder()
    with gate.message():
        delay = gate.run(attempt)
    assert calls == []
    assert 0 < delay <= 0.1
    assert gate.run(attempt) == 4.0
    assert calls == ["status"]


def test_status_stays_quiet_for_a_while_after_a_message():
    clock = Clock(10.0)
    gate = _StatusGate(quiet=0.5, clock=clock.monotonic)
    calls, attempt = attempt_recorder()
    with gate.message():
        pass
    assert gate.run(attempt) == pytest.approx(0.5)
    clock.advance(0.3)
    assert gate.run(attempt) == pytest.approx(0.2)
    assert calls == []
    clock.advance(0.3)
    assert gate.run(attempt) == 4.0
    assert calls == ["status"]


def test_gates_exist_only_while_a_handler_holds_them():
    gates = _StatusGates()
    with gates.message(CHAT):  # no gate yet: nothing to wait for
        pass
    gate = gates.gate(CHAT, 0.5)
    assert gates.gate(CHAT, 9.0) is gate
    del gate
    gc.collect()
    assert len(gates._gates) == 0


def test_reply_waits_for_a_typing_request_in_flight():
    order = []
    started, release = threading.Event(), threading.Event()

    def server(request):
        if request.url.path.endswith("/action"):
            order.append("typing-start")
            started.set()
            assert release.wait(5)
            order.append("typing-end")
            return httpx.Response(204)
        order.append("message")
        return httpx.Response(201, json={"id": "m-1"})

    router = Dispatcher(
        Transport(default=server).bot(),
        self_user_id="self",
        read_mode="off",
        typing_delay=0.01,
    )

    @router.command("slow")
    def slow(context):
        assert started.wait(5)
        threading.Timer(0.2, release.set).start()
        context.reply("done")

    router.handle(command_event("/slow"))
    assert order == ["typing-start", "typing-end", "message"]


def test_no_typing_right_after_the_answer():
    order = []
    typed = threading.Event()

    def server(request):
        if request.url.path.endswith("/action"):
            order.append("typing")
            typed.set()
            return httpx.Response(204)
        order.append("message")
        return httpx.Response(201, json={"id": "m-1"})

    router = Dispatcher(
        Transport(default=server).bot(),
        self_user_id="self",
        read_mode="off",
        typing_delay=0.4,
        typing_interval=0.01,
    )

    @router.command("quick")
    def quick(context):
        assert typed.wait(5)
        context.reply("done")
        threading.Event().wait(0.05)  # work that outlasts the reply, but briefly

    router.handle(command_event("/quick"))
    sent = order.index("message")
    assert "typing" in order[:sent]
    assert "typing" not in order[sent + 1 :]
