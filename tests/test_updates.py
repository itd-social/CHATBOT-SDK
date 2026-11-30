from __future__ import annotations

import threading

import httpx
import pytest
from helpers import (
    Transport,
    strict_limiter,
)

from itd_bot import (
    APIError,
    ChatType,
    ProtocolError,
    ResetRequired,
)


def updates(**changes):
    body = {"events": [], "reset_required": False, "next_event_seq": 5}
    body.update(changes)
    return httpx.Response(200, json=body)


def test_get_updates_sends_cursor_capabilities_and_optional_limit():
    transport = Transport(updates(), updates())
    bot = transport.bot()
    bot.get_updates(3)
    bot.get_updates(3, limit=10)
    first, second = (dict(r.url.params) for r in transport.requests)
    assert first == {
        "since": "3",
        "capabilities": "chat_settings",
        "manual_unread": "1",
    }
    assert second == {**first, "limit": "10"}


@pytest.mark.parametrize(
    "changes",
    [
        {"events": None},
        {"events": {}},
        {"reset_required": "no"},
        {"reset_required": None},
        {"next_event_seq": True},
        {"next_event_seq": "5"},
        {"next_event_seq": -1},
        {"next_event_seq": 1.5},
        {"events": ["x"]},
        {"events": [{"type": 5}]},
        {"events": [{}]},
        {"events": [{"type": "ok"}, None]},
    ],
    ids=[
        "events-null",
        "events-dict",
        "reset-string",
        "reset-null",
        "seq-bool",
        "seq-string",
        "seq-negative",
        "seq-float",
        "event-string",
        "type-int",
        "no-type",
        "second-event-null",
    ],
)
def test_get_updates_rejects_malformed_batches(changes):
    transport = Transport(updates(**changes))
    with pytest.raises(ProtocolError, match="Invalid updates response"):
        transport.bot().get_updates(0)


def test_cursor_that_moves_backwards_is_a_protocol_error():
    transport = Transport(updates(next_event_seq=4))
    with pytest.raises(ProtocolError, match="backwards"):
        transport.bot().get_updates(5)


def test_reset_required_carries_the_whole_response_and_is_checked_first():
    transport = Transport(updates(reset_required=True, next_event_seq=1))
    with pytest.raises(ResetRequired) as info:
        transport.bot().get_updates(9)
    assert info.value.response["next_event_seq"] == 1
    assert isinstance(info.value, ProtocolError)


def batch(events=(), seq=8, **fields):
    return {
        "events": list(events),
        "reset_required": False,
        "next_event_seq": seq,
        **fields,
    }


def test_unknown_events_fields_and_chat_type_are_not_changed():
    event = {"type": "future_event", "chat_type": 73, "future": {"items": [1]}}
    payload = batch([event], future_field="kept")
    transport = Transport(httpx.Response(200, json=payload))
    result = transport.bot(on_protocol_error="skip").get_updates(7)
    assert result == payload and type(result) is dict
    assert type(result["events"][0]["chat_type"]) is int
    assert ChatType(result["events"][0]["chat_type"]).name == "UNKNOWN"


def test_skip_retains_valid_events_and_only_saves_bad_fragments(caplog):
    event = {"type": "future", "message": {"private": "fictional-private-text"}}
    invalid = {"type": 17, "private": "fictional-secret"}
    payload = batch([None, event, invalid, "unexpected"], extension={"kept": True})
    transport = Transport(httpx.Response(200, json=payload))
    bot = transport.bot(on_protocol_error="skip")
    assert bot.get_updates(7) == batch([event], extension={"kept": True})
    assert bot.protocol_errors == (None, invalid, "unexpected")
    assert len(caplog.records) == 3
    assert "fictional-private-text" not in caplog.text
    assert "fictional-secret" not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "unexpected",
        {},
        batch(events=(), events_changed=True) | {"events": {}},
        batch() | {"reset_required": "false"},
        batch() | {"next_event_seq": True},
        batch() | {"next_event_seq": -1},
        batch() | {"next_event_seq": "8"},
        batch() | {"next_event_seq": 8.5},
        batch(seq=6),
    ],
)
def test_bad_envelope_keeps_cursor_and_raw_fragment(payload):
    transport = Transport(httpx.Response(200, json=payload))
    bot = transport.bot(on_protocol_error="skip")
    assert bot.get_updates(7, limit=10) == batch(seq=7)
    assert bot.protocol_errors == (payload,)
    assert transport.requests[0].url.params["since"] == "7"
    assert transport.requests[0].url.params["limit"] == "10"


@pytest.mark.parametrize("mode", ["raise", "skip"])
@pytest.mark.parametrize(
    "payload",
    [batch(seq=1, reset_required=True), {"reset_required": True, "events": None}],
)
def test_reset_required_is_never_hidden(mode, payload):
    transport = Transport(httpx.Response(200, json=payload))
    bot = transport.bot(on_protocol_error=mode)
    with pytest.raises(ResetRequired) as caught:
        bot.get_updates(7)
    assert caught.value.response == payload and bot.protocol_errors == ()


@pytest.mark.parametrize("mode", ["raise", "skip"])
def test_invalid_json_is_kept_as_bytes_only_when_opted_in(mode, caplog):
    raw = b"not-json-fictional-private-text"
    bot = Transport(httpx.Response(200, content=raw)).bot(on_protocol_error=mode)
    if mode == "skip":
        assert bot.get_updates(7) == batch(seq=7)
        assert bot.protocol_errors == (raw,)
    else:
        with pytest.raises(ProtocolError, match="Expected JSON response"):
            bot.get_updates(7)
        assert bot.protocol_errors == ()
    assert raw.decode() not in caplog.text


def test_buffer_is_bounded_and_cannot_be_mutated_through_its_snapshots(monkeypatch):
    bot = Transport().bot(on_protocol_error="skip")
    payload = {"private": [0]}
    monkeypatch.setattr(bot, "request", lambda *a, **kw: payload)
    for number in range(35):
        payload["private"][0] = number
        bot.get_updates(7)
    snapshots = bot.protocol_errors
    assert len(snapshots) == 32
    assert snapshots[0] == {"private": [3]} and snapshots[-1] == {"private": [34]}
    snapshots[0]["private"].clear()
    payload.clear()
    assert bot.protocol_errors[0] == {"private": [3]}


def test_poll_continues_after_bad_response_without_advancing_past_it(monkeypatch):
    event = {"type": "future_event", "chat_type": 73}
    transport = Transport(
        httpx.Response(200, json=[]), httpx.Response(200, json=batch([event]))
    )
    bot = transport.bot(on_protocol_error="skip")
    stop = threading.Event()
    seen, checkpoints, pauses = [], [], []

    def handle(item):
        seen.append(item)
        stop.set()

    monkeypatch.setattr(
        "itd_bot._updates.pause", lambda stopped, delay: pauses.append(delay) or False
    )
    bot.poll(7, handle, on_checkpoint=checkpoints.append, stop=stop)
    assert seen == [event] and checkpoints == [7, 8] and pauses == [2.0]
    assert [request.url.params["since"] for request in transport.requests] == ["7", "7"]


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_http_errors_are_not_swallowed(status):
    bot = Transport(httpx.Response(status, json={})).bot(
        on_protocol_error="skip", get_retries=0, limiter=strict_limiter()
    )
    with pytest.raises(APIError):
        bot.get_updates(7)
    assert bot.protocol_errors == ()
