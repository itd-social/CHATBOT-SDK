from __future__ import annotations

import httpx
import pytest
from helpers import BASE, Transport

from itd_bot import (
    APIError,
    BlockedError,
    Bot,
    MessagesClosedError,
    NukstaRequiredError,
)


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


OK = {"ok": True}


def ok_bot(**kwargs):
    transport = Transport(default=httpx.Response(200, json=OK))
    return transport, transport.bot(**kwargs)


@pytest.mark.parametrize(
    "base_url",
    [
        "",
        "example.test",
        "ftp://example.test",
        "file:///tmp/x",
        "https://",
        "https://example.test?x=1",
        "https://example.test/base#fragment",
    ],
)
def test_constructor_rejects_unusable_base_urls(base_url):
    with pytest.raises(ValueError, match="base_url"):
        Bot("fictional-token", base_url=base_url)


@pytest.mark.parametrize("token", ["", "line\nbreak", "carriage\rreturn"])
def test_set_token_rejects_invalid_tokens_and_keeps_the_old_one(token):
    transport, bot = ok_bot()
    with pytest.raises(ValueError, match="valid bearer token"):
        bot.set_token(token)
    bot.get_unread_count()
    assert transport.requests[0].headers["authorization"] == "Bearer fictional-token"


@pytest.mark.parametrize(
    "path",
    [
        "api/no-slash",
        "/other/path",
        "/api/x?query=1",
        "/api/x#fragment",
        "/api/x\\y",
        "/api/../secret",
        "/api/./x",
        "/api/%2e%2e/secret",
        "/api/%2E/x",
        "/v1/%2e%2E/x",
    ],
)
def test_unsafe_api_paths_are_refused(path):
    transport, bot = ok_bot()
    with pytest.raises(ValueError, match="safe"):
        bot.api_request("GET", path)
    assert transport.requests == []


@pytest.mark.parametrize("header", ["Authorization", "COOKIE", "host"])
def test_managed_headers_cannot_be_overridden(header):
    transport, bot = ok_bot()
    with pytest.raises(ValueError, match="managed by the SDK"):
        bot.api_request("GET", "/api/x", headers={header: "value"})
    assert transport.requests == []


def test_raw_success_returns_the_response_and_error_still_raises():
    transport = Transport(
        httpx.Response(204),
        httpx.Response(500, json={"error": {"message": "broken"}}),
    )
    bot = transport.bot()
    response = bot.api_request("POST", "/api/x", raw=True)
    assert isinstance(response, httpx.Response) and response.status_code == 204
    with pytest.raises(APIError) as info:
        bot.api_request("POST", "/api/x", raw=True)
    assert info.value.status == 500


ERRORS = [
    ("nuksta_required", NukstaRequiredError),
    ("blocked", BlockedError),
    ("messages_closed", MessagesClosedError),
]


FILE_ID = "11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize(("code", "expected"), ERRORS)
@pytest.mark.parametrize("wrapped", [False, True], ids=["flat", "wrapped"])
@pytest.mark.parametrize("operation", ["send", "get", "download", "refresh"])
def test_known_code_preserves_api_error_and_response(
    tmp_path, caplog, code, expected, wrapped, operation
):
    detail = {"code": code, "message": "Denied", "errors": ["field"]}
    payload = {"error": detail, "private": "FICTIONAL-PRIVATE"} if wrapped else detail
    response = httpx.Response(403, headers={"Retry-After": "7"}, json=payload)
    script = []
    if operation == "download":
        script = [
            httpx.Response(
                200,
                json={
                    "links": [{"fileId": FILE_ID, "url": f"/v1/chat-files/{FILE_ID}"}]
                },
            ),
            httpx.Response(204),
        ]
    transport = Transport(*script, response)
    target = tmp_path / "download.bin"
    with transport.client() as client:
        if operation == "refresh":
            bot = Bot.from_refresh_token(
                "fictional-refresh", base_url=BASE, client=client, session_path=None
            )
        else:
            bot = Bot("fictional-access", base_url=BASE, client=client, get_retries=4)
        with pytest.raises(APIError) as caught:
            if operation == "send":
                bot.send_message("chat-1", "hello")
            elif operation == "download":
                bot.download_file("chat-1", FILE_ID, destination=target)
            else:
                bot.get_unread_count()
    error = caught.value
    assert type(error) is expected
    assert (error.status, error.code, error.errors, error.retry_after) == (
        403,
        code,
        ["field"],
        "7",
    )
    assert error.response == payload
    assert str(error) == (
        "Session refresh failed" if operation == "refresh" else "Denied"
    )
    assert len(transport.requests) == (3 if operation == "download" else 1)
    assert not target.exists()
    assert "FICTIONAL-PRIVATE" not in caplog.text


def test_non_json_error_response_has_no_raw_json():
    transport = Transport(httpx.Response(403, content=b"not-json"))
    with transport.client() as client:
        bot = Bot("fictional-access", base_url=BASE, client=client)
        with pytest.raises(APIError) as caught:
            bot.send_message("chat-1", "hello")
    assert type(caught.value) is APIError and caught.value.response is None


def test_existing_api_error_import_paths_are_preserved():
    from itd_bot.auth import APIError as AuthAPIError
    from itd_bot.client import APIError as ClientAPIError

    assert AuthAPIError is ClientAPIError is APIError


@pytest.fixture(autouse=True)
def fixed_jitter(monkeypatch):
    monkeypatch.setattr("itd_bot.polling.random.random", lambda: 0.0)


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr("itd_bot.polling.time.sleep", calls.append)
    return calls


class CountingLimiter:
    def __init__(self):
        self.acquired = []

    def acquire(self, method, path, *, cost=1, account=None):
        self.acquired.append(method)

    def observe(self, response, method, path, *, account=None):
        pass


def http_bot(handler, **kwargs):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    kwargs.setdefault("limiter", CountingLimiter())
    return Bot("token", base_url="https://example.test", client=client, **kwargs)


def test_get_is_retried_after_transport_error_and_5xx(sleeps):
    answers = [
        httpx.ConnectError("down"),
        httpx.Response(503),
        httpx.Response(200, json={"ok": 1}),
    ]
    seen = []

    def handler(req):
        seen.append(req.method)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    bot = http_bot(handler)
    assert bot.api_request("GET", "/api/users/me") == {"ok": 1}
    assert seen == ["GET"] * 3 and sleeps == [0.5, 1.0]
    assert bot._transport.limiter.acquired == ["GET"] * 3
    bot.close()


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("failure", ["connect", "503"])
def test_writes_are_never_repeated(sleeps, method, failure):
    count = []

    def handler(req):
        count.append(req.method)
        if failure == "connect":
            raise httpx.ConnectError("down")
        return httpx.Response(503, json={"message": "no"})

    bot = http_bot(handler)
    expected = httpx.ConnectError if failure == "connect" else APIError
    with pytest.raises(expected):
        bot.api_request(method, "/api/things", json={"a": 1})
    assert count == [method] and sleeps == []
    bot.close()


def test_refresh_does_not_use_up_get_attempts(sleeps):
    statuses = [401, 503, 200]
    seen = []

    def handler(req):
        seen.append(req.headers["Authorization"])
        status = statuses.pop(0)
        return httpx.Response(status, json={"ok": status})

    bot = http_bot(
        handler, refresh_token="refresh-value", session_path=None, get_retries=1
    )
    session = bot._transport._refresh_session

    def refresh(rejected, generation):
        session._access_token, session._generation = "fresh", generation + 1
        return "fresh"

    session.refresh_after_401 = refresh
    assert bot.api_request("GET", "/api/users/me") == {"ok": 200}
    # The 401 retry is free: the one allowed GET retry is still left for the 503.
    assert seen == ["Bearer token", "Bearer fresh", "Bearer fresh"]
    assert sleeps == [0.5]
    bot.close()


def test_failed_refresh_is_not_repeated(sleeps):
    count, refreshes = [], []

    def handler(req):
        count.append(1)
        return httpx.Response(401, json={"message": "expired"})

    def refresh(rejected, generation):
        refreshes.append(1)
        raise APIError(503, "Session refresh failed")

    bot = http_bot(handler, refresh_token="refresh-value", session_path=None)
    bot._transport._refresh_session.refresh_after_401 = refresh
    with pytest.raises(APIError) as info:
        bot.api_request("GET", "/api/users/me")
    assert info.value.status == 503 and len(count) == 1 and refreshes == [1]
    assert sleeps == []
    bot.close()


def test_scheduled_refresh_failure_is_not_repeated_by_get_retries(monkeypatch, sleeps):
    bot = Bot("fake", get_retries=2)
    attempts = []

    def failing_refresh():
        attempts.append(1)
        raise httpx.ConnectError("refresh down")

    monkeypatch.setattr(bot._transport, "access_state", failing_refresh)
    with pytest.raises(httpx.ConnectError):
        bot.get_chats()
    assert attempts == [1] and sleeps == []
    bot.close()
