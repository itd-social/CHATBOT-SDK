from __future__ import annotations

import json
import uuid
from copy import deepcopy
from unittest.mock import ANY

import httpx
import pytest
from helpers import (
    API,
    BASE,
    FAR_FUTURE,
    Transport,
    jwt,
    sent_json,
)

from itd_bot import (
    APIError,
    Bot,
    MessageValidationError,
    ProtocolError,
    StaleClientMessageIdError,
)
from itd_bot._messenger import _uuid7


def make_bot(handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return Bot("secret", base_url="https://example.test", client=client), client


def test_send_and_encoding():
    def handler(req):
        assert req.url.path == "/api/v1/messenger/chats/chat/messages"
        assert req.headers["Authorization"] == "Bearer secret"
        assert json.loads(req.content) == {
            "text": "hello",
            "reply_to_id": "m",
            "client_message_id": "c",
        }
        return httpx.Response(200, json={"message_id": "m2"})

    bot, client = make_bot(handler)
    assert (
        bot.send_message("chat", "hello", reply_to_id="m", client_message_id="c")[
            "message_id"
        ]
        == "m2"
    )
    client.close()


OK = {"ok": True}


def ok_bot(**kwargs):
    transport = Transport(default=httpx.Response(200, json=OK))
    return transport, transport.bot(**kwargs)


CASES = [
    (
        "send_message_to_user_encodes_the_id",
        lambda b: b.send_message_to_user("a/b c", "hi"),
        "POST",
        "/users/a%2Fb%20c/messages",
        {},
        {"text": "hi", "client_message_id": ANY},
    ),
    (
        "edit_message_attachments",
        lambda b: b.edit_message(
            "chat-1", "msg-1", "new", attachments=["file-1"], entities=[{"t": 1}]
        ),
        "PATCH",
        "/chats/chat-1/messages/msg-1",
        {},
        {"text": "new", "attachments": ["file-1"], "entities": [{"t": 1}]},
    ),
    (
        "create_direct_chat",
        lambda b: b.create_direct_chat("user-1"),
        "POST",
        "/chats/dm",
        {},
        {"target_user_id": "user-1"},
    ),
    (
        "accept_chat",
        lambda b: b.accept_chat("chat-1"),
        "POST",
        "/chats/chat-1/accept",
        {},
        None,
    ),
    (
        "get_unread_count",
        lambda b: b.get_unread_count(),
        "GET",
        "/chats/unread",
        {"manual_unread": "1"},
        None,
    ),
    (
        "get_presence",
        lambda b: b.get_presence("user-1"),
        "GET",
        "/presence/user-1",
        {},
        None,
    ),
    (
        "get_presence_many",
        lambda b: b.get_presence_many(["user-1", "user-2"]),
        "POST",
        "/presence",
        {},
        {"user_ids": ["user-1", "user-2"]},
    ),
    (
        "mark_voice_heard",
        lambda b: b.mark_voice_heard("chat-1", "msg-1"),
        "POST",
        "/chats/chat-1/messages/msg-1/heard",
        {},
        None,
    ),
    (
        "get_heard_messages",
        lambda b: b.get_heard_messages("chat-1", ["msg-1", "msg-2"]),
        "POST",
        "/chats/chat-1/heard",
        {},
        {"message_ids": ["msg-1", "msg-2"]},
    ),
    (
        "set_pinned",
        lambda b: b.set_pinned("chat-1", True),
        "PATCH",
        "/chats/chat-1/pin",
        {},
        {"is_pinned": True},
    ),
    (
        "set_muted",
        lambda b: b.set_muted("chat-1", True),
        "PATCH",
        "/chats/chat-1/mute",
        {},
        {"is_muted": True},
    ),
    (
        "delete_chat_for_everyone",
        lambda b: b.delete_chat("chat-1", for_everyone=True),
        "POST",
        "/chats/chat-1/delete",
        {},
        {"for_everyone": True},
    ),
    (
        "clear_history_for_everyone",
        lambda b: b.clear_history("chat-1", for_everyone=True),
        "POST",
        "/chats/chat-1/clear-history-all",
        {},
        None,
    ),
]


@pytest.mark.parametrize(
    ("call", "method", "path", "query", "body"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_method_sends_the_expected_request(call, method, path, query, body):
    transport, bot = ok_bot()
    assert call(bot) == OK
    (request,) = transport.requests
    assert request.method == method
    assert request.url.raw_path.split(b"?")[0].decode() == API + path
    assert dict(request.url.params) == query
    if body is None:
        assert request.content == b""
    else:
        assert sent_json(request) == body
    assert request.headers["authorization"] == "Bearer fictional-token"


@pytest.mark.parametrize(
    "call",
    [
        lambda b: b.send_message_to_user("", "hi"),
        lambda b: b.send_message_to_user(".", "hi"),
        lambda b: b.get_presence(".."),
        lambda b: b.accept_chat(""),
        lambda b: b.mark_voice_heard("chat-1", ""),
        lambda b: b.get_messages_around("chat-1", ".."),
        lambda b: b.set_pinned("", True),
        lambda b: b.delete_chat(None),
    ],
    ids=[
        "empty-user",
        "dot-user",
        "dotdot-user",
        "empty-chat",
        "empty-message",
        "dotdot-message",
        "empty-chat-pin",
        "none-chat",
    ],
)
def test_bad_ids_are_rejected_before_any_request(call):
    transport, bot = ok_bot()
    with pytest.raises(ValueError):
        call(bot)
    assert transport.requests == []


def reaction(emoji):
    return {"type": "emoji", "emoji": emoji}


def current_reactions():
    return {
        "reaction_version": "v7",
        "reactions": [
            {"reaction": reaction("a"), "chosen": True},
            {"reaction": reaction("b"), "chosen": False},
            {"reaction": reaction("c"), "chosen": True},
        ],
    }


def test_add_reaction_keeps_chosen_ones_and_does_not_duplicate():
    transport = Transport(
        httpx.Response(200, json=current_reactions()),
        httpx.Response(200, json=OK),
        httpx.Response(200, json=current_reactions()),
        httpx.Response(200, json=OK),
    )
    bot = transport.bot()
    bot.add_reaction("chat-1", "msg-1", "z")
    bot.add_reaction("chat-1", "msg-1", "a")
    first, second = sent_json(transport.requests[1]), sent_json(transport.requests[3])
    assert first["reactions"] == [reaction("a"), reaction("c"), reaction("z")]
    assert second["reactions"] == [reaction("a"), reaction("c")]
    assert first["expected_version"] == "v7" and first["operation_id"]
    assert transport.requests[1].method == "PUT"


def test_get_post_rejects_a_different_post():
    transport = Transport(httpx.Response(200, json={"data": {"id": "post-2"}}))
    with pytest.raises(ProtocolError, match="does not match"):
        transport.bot().get_post("post-1")


@pytest.fixture(
    params=[
        ["client-1", "client-2"],
        {"msg-2": "client-2", "msg-1": "client-1"},
    ],
    ids=["list", "mapping"],
)
def client_ids(request):
    return deepcopy(request.param)


def test_forward_maps_legacy_ids_and_preserves_raw_response(client_ids):
    response = {"messages": [{"message_id": "forwarded-1", "unknown": True}]}
    transport = Transport(httpx.Response(200, json=response))
    original = deepcopy(client_ids)
    message_ids = ["msg-1", "msg-2"]
    with transport.client() as client:
        bot = Bot("fictional-token", base_url=BASE, client=client)
        result = bot.forward_messages(
            "target", "source", message_ids, client_message_ids=client_ids
        )
    assert isinstance(result, dict) and result == response
    (request,) = transport.requests
    assert request.method == "POST"
    assert request.url.path == API + "/chats/target/messages/forward"
    assert sent_json(request) == {
        "source_chat_id": "source",
        "message_ids": ["msg-1", "msg-2"],
        "client_message_ids": {"msg-1": "client-1", "msg-2": "client-2"},
    }
    assert client_ids == original and message_ids == ["msg-1", "msg-2"]


@pytest.mark.parametrize(
    "client_ids", [["client-1"], ["client-1", "client-2", "client-3"]]
)
def test_forward_mismatched_list_keeps_server_validation(client_ids):
    transport = Transport(httpx.Response(400, json={"error": {"code": "BAD_REQUEST"}}))
    with transport.client() as client:
        bot = Bot("fictional-token", base_url=BASE, client=client)
        with pytest.raises(APIError) as caught:
            bot.forward_messages(
                "target", "source", ["msg-1", "msg-2"], client_message_ids=client_ids
            )
    assert caught.value.status == 400 and caught.value.code == "BAD_REQUEST"
    (request,) = transport.requests
    assert sent_json(request)["client_message_ids"] == client_ids


STALE = "client_message_id is stale or clock is incorrect"


def test_uuid7_matches_rfc9562_appendix_a6(monkeypatch):
    expected = uuid.UUID("017f22e2-79b0-7cc3-98c4-dc0c0c07398f")
    timestamp = 0x017F22E279B0
    random = (0xCC3 << 62) | 0x18C4DC0C0C07398F
    monkeypatch.setattr(
        "itd_bot._messenger.time.time_ns", lambda: timestamp * 1_000_000
    )
    monkeypatch.setattr(
        "itd_bot._messenger.secrets.randbits",
        lambda n: random if n == 74 else pytest.fail("wrong entropy size"),
    )
    assert _uuid7() == str(expected)


@pytest.mark.parametrize("method", ["send_message", "send_message_to_user"])
@pytest.mark.parametrize(
    "explicit", ["legacy-non-uuid", "", "5b570a0d-17d3-42b3-88cf-ce41b2af9d46"]
)
def test_explicit_ids_keep_their_previous_wire_form(monkeypatch, method, explicit):
    monkeypatch.setattr(
        "itd_bot._messenger._uuid7", lambda: pytest.fail("explicit ID was replaced")
    )
    transport = Transport(httpx.Response(201, json={"message_id": "m"}))
    getattr(transport.bot(), method)("target", "hello", client_message_id=explicit)
    expected = (
        {"text": "hello", "client_message_id": explicit}
        if explicit
        else {"text": "hello"}
    )
    if method == "send_message":
        expected["reply_to_id"] = None
    assert sent_json(transport.requests[0]) == expected


def test_401_refresh_reuses_the_same_generated_id():
    transport = Transport(
        httpx.Response(401, json={}),
        httpx.Response(200, json={"accessToken": jwt("self", FAR_FUTURE + 60)}),
        httpx.Response(201, json={"message_id": "m"}),
    )
    bot = transport.bot(
        token=jwt("self"), refresh_token="fictional-refresh", session_path=None
    )
    bot.send_message("chat", "hello")
    assert sent_json(transport.requests[0]) == sent_json(transport.requests[2])
    assert uuid.UUID(sent_json(transport.requests[0])["client_message_id"]).version == 7
    assert bot.refresh_count == 1


@pytest.mark.parametrize("field", ["message", "detail"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_stale_error_is_apierror_with_original_metadata(field, wrapped):
    detail = {
        field: STALE,
        "code": "BAD_REQUEST",
        "errors": {"field": "client_message_id"},
    }
    response = {"error": detail} if wrapped else detail
    transport = Transport(httpx.Response(400, json=response))
    with pytest.raises(StaleClientMessageIdError) as caught:
        transport.bot().send_message("chat", "hello")
    error = caught.value
    assert isinstance(error, APIError) and error.status == 400
    assert str(error) == STALE and error.code == "BAD_REQUEST"
    assert error.response == response and error.errors == detail["errors"]
    assert len(transport.requests) == 1


OPERATIONS = ["send_message", "send_message_to_user", "edit_message"]


def invoke(bot, operation, text, **options):
    args = (
        ("target", "message-1", text)
        if operation == "edit_message"
        else ("target", text)
    )
    return getattr(bot, operation)(*args, **options)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "text",
    ["", "x" * 4096, "я" * 4096, "🙂" * 2048, "🙂" * 2047 + "ab", "e\u0301" * 2048],
)
def test_enabled_accepts_utf16_boundary_without_truncation(operation, text):
    transport = Transport(httpx.Response(200, json={}))
    invoke(transport.bot(), operation, text, validate_limits=True)
    request = transport.requests[0]
    assert sent_json(request)["text"] == text
    assert request.method == ("PATCH" if operation == "edit_message" else "POST")
    expected = (
        "/users/target/messages"
        if operation == "send_message_to_user"
        else "/chats/target/messages"
    )
    if operation == "edit_message":
        expected += "/message-1"
    assert request.url.path.endswith(expected)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "text", ["x" * 4097, "🙂" * 2048 + "x", "🙂" * 4096, "\ud800" * 4097]
)
def test_enabled_rejects_oversized_text_before_http_and_id_generation(
    monkeypatch, operation, text, caplog
):
    monkeypatch.setattr(
        "itd_bot._messenger._uuid7",
        lambda: pytest.fail("ID generated before validation"),
    )
    transport = Transport()
    with pytest.raises(MessageValidationError, match="4096.*UTF-16") as caught:
        invoke(transport.bot(), operation, text, validate_limits=True)
    assert isinstance(caught.value, ValueError) and not transport.requests
    assert not caplog.text and text not in str(caught.value)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "entities,match",
    [
        ([{"type": "bold"}] * 51, "50"),
        ([{"type": "sticker", "sticker_id": "fictional-private-id"}], "issues/17"),
    ],
)
def test_enabled_rejects_entities_without_http_or_payload_disclosure(
    operation, entities, match, caplog
):
    transport = Transport()
    with pytest.raises(ValueError, match=match) as caught:
        invoke(
            transport.bot(),
            operation,
            "fictional-private-text",
            entities=entities,
            validate_limits=True,
        )
    assert type(caught.value) is MessageValidationError
    assert not transport.requests and not caplog.text
    assert "fictional-private" not in str(caught.value)


def test_profile_identifier_is_encoded_as_one_path_segment():
    def handler(request):
        assert request.url.raw_path == b"/api/users/name%2Fother"
        return httpx.Response(200, json={"id": "u"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot("token", base_url="https://example.test", client=client)
        assert bot.get_user("name/other").id == "u"
