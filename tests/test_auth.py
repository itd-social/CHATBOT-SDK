from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from helpers import (
    BASE,
    Transport,
    jwt,
    patch_os,
)

import itd_bot.auth as auth
from itd_bot import (
    APIError,
    Bot,
    ProtocolError,
    RateLimitConfig,
    RateLimiter,
    RateLimitError,
    SessionStorageError,
)
from itd_bot.auth import RefreshSession


def session_jwt(subject, expiry):
    payload = (
        base64.urlsafe_b64encode(json.dumps({"sub": subject, "exp": expiry}).encode())
        .decode()
        .rstrip("=")
    )
    return f"header.{payload}.signature"


def test_refresh_rotation_and_restart(tmp_path):
    calls = []
    path = tmp_path / "session.json"

    def handler(request):
        calls.append(request)
        if request.url.path == "/api/v1/auth/refresh":
            assert request.headers["origin"] == "https://example.test"
            assert request.headers["x-device-id"]
            assert request.content == b""
            expected = (
                "old"
                if len([x for x in calls if x.url.path.endswith("/refresh")]) == 1
                else "new"
            )
            assert request.headers["cookie"] == "refresh_token=" + expected
            return httpx.Response(
                200,
                headers=[
                    ("set-cookie", "refresh_token=; Path=/; Max-Age=0"),
                    ("set-cookie", "refresh_token=new; Path=/api/v1/auth; HttpOnly"),
                ],
                json={"accessToken": session_jwt("user", time.time() + 900)},
            )
        assert request.headers["authorization"].startswith("Bearer header.")
        return httpx.Response(200, json={"chats": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot.from_refresh_token(
            "old", session_path=path, base_url="https://example.test", client=client
        )
        bot.get_chats()
        assert json.loads(path.read_text())["refresh_token"] == "new"
        restarted = Bot.from_refresh_token(
            "old", session_path=path, base_url="https://example.test", client=client
        )
        restarted.get_chats()
        assert len([x for x in calls if x.url.path.endswith("/refresh")]) == 2


def test_refresh_on_401_and_no_unbounded_retry():
    sent = []

    def handler(req):
        sent.append((req.url.path, req.headers.get("authorization")))
        if req.url.path.endswith("/refresh"):
            return httpx.Response(200, json={"accessToken": "updated"})
        if req.headers["authorization"] == "Bearer old-access":
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED"}})
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot(
            "old-access",
            refresh_token="refresh",
            session_path=None,
            base_url="https://example.test",
            client=client,
        )
        assert bot.send_message("chat", "hello") == {"ok": True}
    assert len(sent) == 3
    assert sent[1][0].endswith("/refresh")
    assert sent[-1][1] == "Bearer updated"


def test_concurrent_401_when_refresh_returns_same_access_token():
    barrier = threading.Barrier(3)
    counts = {}
    refreshes = []
    lock = threading.Lock()

    def handler(req):
        if req.url.path.endswith("/refresh"):
            with lock:
                refreshes.append(1)
            return httpx.Response(200, json={"accessToken": "same"})
        thread_id = threading.get_ident()
        with lock:
            counts[thread_id] = counts.get(thread_id, 0) + 1
            count = counts[thread_id]
        if count == 1:
            barrier.wait(timeout=5)
            return httpx.Response(401)
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot(
            "same",
            refresh_token="seed",
            session_path=None,
            base_url="https://example.test",
            client=client,
        )
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: bot.get_chats(), range(3)))
    assert len(refreshes) == 1 and all(x["ok"] for x in results)


def test_second_401_does_not_retry_and_multipart_not_replayed():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/refresh"):
            return httpx.Response(200, json={"accessToken": "new"})
        return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot(
            "old",
            refresh_token="seed",
            session_path=None,
            base_url="https://example.test",
            client=client,
        )
        with pytest.raises(APIError):
            bot.get_chats()
        assert len(calls) == 3
        calls.clear()
        with pytest.raises(APIError):
            bot.api_request(
                "POST", "/api/files/upload", files={"file": ("a.txt", b"x")}
            )
        assert calls == ["/api/files/upload"]


def test_account_binding_persists_across_restarts(tmp_path):
    state = tmp_path / "state"
    subjects = iter(["original", "different", "different"])

    def handler(req):
        if req.url.path.endswith("/refresh"):
            return httpx.Response(
                200,
                json={"accessToken": session_jwt(next(subjects), time.time() + 900)},
            )
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = Bot.from_refresh_token(
            "seed", session_path=state, base_url="https://example.test", client=client
        )
        assert first.get_chats() == {"ok": True}
        assert json.loads(state.read_text())["subject"] == "original"
        for _ in range(2):
            restarted = Bot.from_refresh_token(
                "seed",
                session_path=state,
                base_url="https://example.test",
                client=client,
            )
            with pytest.raises(ProtocolError):
                restarted.get_chats()
            with pytest.raises(ProtocolError):
                restarted.set_token(session_jwt("different", time.time() + 900))


def test_failed_rotation_save_blocks_further_requests(tmp_path, monkeypatch):
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/refresh"):
            return httpx.Response(
                200,
                headers={"set-cookie": "refresh_token=rotated; Path=/api/v1/auth"},
                json={"accessToken": "new"},
            )
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot(
            "old",
            refresh_token="seed",
            session_path=tmp_path / "state",
            base_url="https://example.test",
            client=client,
        )

        def fail_save():
            raise SessionStorageError("storage unavailable")

        monkeypatch.setattr(bot._transport._refresh_session, "_save", fail_save)
        with pytest.raises(SessionStorageError):
            bot.get_chats()
        previous = len(calls)
        with pytest.raises(SessionStorageError):
            bot.get_chats()
        assert len(calls) == previous


SEED = "fictional-seed"


STORED = "fictional-stored-token"


def disk_full(*args, **kwargs):
    raise OSError("disk full")


def session(
    tmp_path, transport, *, seed=SEED, access_token=None, name="session.json", **kw
):
    path = tmp_path / name if name else None
    return RefreshSession(
        seed,
        client=transport.client(),
        base_url=BASE,
        session_path=path,
        access_token=access_token,
        **kw,
    )


def refreshed(cookie=None, *, access=None):
    headers = []
    if cookie is not None:
        headers.append(("set-cookie", f"refresh_token={cookie}; Path=/api/v1/auth"))
    return httpx.Response(
        200, headers=headers, json={"accessToken": access or jwt("alice")}
    )


def stored(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_state(path, *, seed=SEED, drop=(), **changes):
    state = {
        "version": 1,
        "seed_fingerprint": hashlib.sha256(seed.encode("ascii")).hexdigest(),
        "base_url": BASE,
        "refresh_token": STORED,
        "subject": "alice",
        **changes,
    }
    for key in drop:
        del state[key]
    path.write_text(json.dumps(state), encoding="utf-8")


def leftovers(directory):
    return sorted(p.name for p in directory.iterdir())


@pytest.mark.parametrize(
    "changes",
    [
        {"subject": 123},
        {"subject": ["alice"]},
        {"version": 2},
        {"base_url": "https://other.test"},
        {"seed_fingerprint": "0" * 64},
        {"refresh_token": "has space"},
        {"refresh_token": 5},
        {"refresh_token": "x" * 8193},
        {"drop": ("refresh_token",)},
    ],
    ids=[
        "subject-not-string",
        "subject-list",
        "unknown-version",
        "other-base-url",
        "other-initial-token",
        "token-with-space",
        "token-not-string",
        "token-too-long",
        "token-missing",
    ],
)
def test_unusable_saved_session_is_refused_and_left_untouched(tmp_path, changes):
    path = tmp_path / "session.json"
    write_state(path, **changes)
    before = path.read_bytes()
    transport = Transport()
    with pytest.raises(SessionStorageError) as info:
        session(tmp_path, transport, access_token=jwt("alice"))
    assert path.read_bytes() == before
    assert transport.requests == []
    assert STORED not in str(info.value) and SEED not in str(info.value)


@pytest.mark.parametrize("failing", ["replace", "fsync"])
def test_failed_save_keeps_the_previous_session_and_removes_the_temp_file(
    tmp_path, monkeypatch, failing
):
    transport = Transport(refreshed("rotated-cookie"))
    current = session(tmp_path, transport)
    path = tmp_path / "session.json"
    before = path.read_bytes()
    patch_os(monkeypatch, auth, **{failing: disk_full})
    with pytest.raises(SessionStorageError) as info:
        current.get_access_token()
    assert isinstance(info.value.__cause__, OSError)
    assert path.read_bytes() == before
    assert leftovers(tmp_path) == ["session.json"]


def test_rotated_cookie_survives_a_failed_save_and_the_old_one_is_not_reused(
    tmp_path, monkeypatch
):
    transport = Transport(refreshed("rotated-one"), refreshed("rotated-two"))
    current = session(tmp_path, transport)
    path = tmp_path / "session.json"
    real_replace, failures = os.replace, [1]

    def flaky_replace(source, target):
        if failures[0]:
            failures[0] -= 1
            raise OSError("disk full")
        real_replace(source, target)

    patch_os(monkeypatch, auth, replace=flaky_replace)
    with pytest.raises(SessionStorageError):
        current.get_access_token()
    assert stored(path)["refresh_token"] == SEED

    assert current.get_access_token()
    cookies = [request.headers["cookie"] for request in transport.requests]
    assert cookies == [f"refresh_token={SEED}", "refresh_token=rotated-one"]
    assert stored(path)["refresh_token"] == "rotated-two"
    assert current.refresh_count == 1


def test_refresh_429_sets_a_cooldown_that_blocks_the_next_attempt(tmp_path):
    transport = Transport(httpx.Response(429, headers={"Retry-After": "9"}, json={}))
    current = session(
        tmp_path,
        transport,
        rate_limits=RateLimiter(
            RateLimitConfig(enabled=False, wait=False), monotonic=lambda: 100.0
        ),
    )
    with pytest.raises(RateLimitError) as first:
        current.get_access_token()
    assert first.value.retry_after_seconds == 9 and not first.value.locally_blocked
    with pytest.raises(RateLimitError) as second:
        current.get_access_token()
    assert second.value.locally_blocked
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "header",
    [
        "refresh_token=; Path=/",
        "refresh_token=; Path=/; Max-Age=0",
        "refresh_token=gone-value; Path=/; Max-Age=0",
    ],
    ids=["empty", "empty-expired", "expired"],
)
def test_cookie_deleted_by_the_server_is_a_protocol_error(tmp_path, header):
    refresh_response = httpx.Response(
        200, headers=[("set-cookie", header)], json={"accessToken": jwt("alice")}
    )
    transport = Transport(refresh_response)
    current = session(tmp_path, transport)
    before = (tmp_path / "session.json").read_bytes()
    with pytest.raises(ProtocolError, match="removed"):
        current.get_access_token()
    assert (tmp_path / "session.json").read_bytes() == before
    assert current.refresh_count == 0
