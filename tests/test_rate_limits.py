from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime

import httpx
import pytest

from itd_bot import (
    Bot,
    RateLimitConfig,
    RateLimiter,
    RateLimitError,
    UploadQuotaError,
)
from itd_bot.rate_limits import default_limiter


def test_http_date_and_frontend_fallbacks():
    state = RateLimiter(
        RateLimitConfig(enabled=False, wait=False),
        monotonic=lambda: 0,
        wall_time=lambda: 1_000,
    )
    date = format_datetime(datetime.fromtimestamp(1015, timezone.utc), usegmt=True)
    for headers, method, path, expected in [
        ({"Retry-After": date}, "GET", "/x", 15),
        ({"Retry-After": "invalid"}, "POST", "/api/v1/messenger/chats/c/messages", 2),
        ({}, "POST", "/api/v1/messenger/users/u/messages", 2),
        ({}, "GET", "/other", 30),
    ]:
        with pytest.raises(RateLimitError) as exc:
            state.observe(httpx.Response(429, headers=headers), method, path)
        assert exc.value.retry_after_seconds == expected


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        with self.lock:
            self.sleeps.append(seconds)
            self.now += seconds


def jwt(sub=None, **claims):
    import base64
    import json

    if sub is not None:
        claims["sub"] = sub
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return "header." + payload.rstrip("=") + ".signature"


def limiter(clock, **options):
    return RateLimiter(
        RateLimitConfig(**options), monotonic=clock.read, sleep=clock.sleep
    )


def test_default_settings_and_origin_sharing():
    config = RateLimitConfig()
    assert config.requests_per_minute == 80
    assert (
        config.send_burst,
        config.edit_burst,
        config.reaction_burst,
        config.delete_for_me_burst,
    ) == (4, 4, 12, 8)
    assert default_limiter("https://one.test") is default_limiter("https://one.test")
    assert default_limiter("https://one.test") is not default_limiter(
        "https://two.test"
    )


def test_rolling_window_counts_errors_and_all_routes():
    clock = Clock()
    gate = limiter(clock, requests_per_minute=2, min_interval=0)
    gate.acquire("GET", "/api/users/me")
    gate.acquire("POST", "/api/v1/auth/refresh")
    gate.acquire("GET", "/v1/chat-files/file")
    assert clock.now == 60
    gate.acquire("GET", "/api/unknown")
    assert clock.now == 60
    gate.acquire("GET", "/api/unknown")
    assert clock.now == 120


def test_cooldown_crosses_methods_and_ids_but_not_groups():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    with pytest.raises(RateLimitError):
        gate.observe(
            httpx.Response(429, headers={"Retry-After": "8"}),
            "POST",
            "/api/v1/messenger/chats/a/messages",
        )
    gate.acquire("GET", "/api/v1/messenger/chats/a/messages")
    assert clock.now == 0
    gate.acquire("POST", "/api/v1/messenger/chats/a/messages/forward")
    assert clock.now == 8


def test_global_cooldown_and_milliseconds_take_longer_delay():
    clock = Clock()
    gate = limiter(clock)
    with pytest.raises(RateLimitError) as error:
        gate.observe(
            httpx.Response(
                429,
                headers={
                    "Retry-After": "1",
                    "X-RateLimit-Retry-After-Ms": "3200",
                    "X-RateLimit-Scope": "ip_flood",
                },
            ),
            "GET",
            "/api/a",
        )
    assert error.value.retry_after_seconds == 4
    gate.acquire("GET", "/api/b")
    assert clock.now == 4


def test_upload_budget_is_not_a_timed_rate_limit():
    clock = Clock()
    gate = limiter(clock)
    with pytest.raises(UploadQuotaError) as error:
        gate.observe(
            httpx.Response(
                429,
                headers={"Retry-After": "60"},
                json={"error": {"code": "UPLOAD_QUOTA_EXCEEDED"}},
            ),
            "POST",
            "/api/v1/messenger/media/upload/init",
        )
    assert error.value.code == "UPLOAD_QUOTA_EXCEEDED"
    assert not isinstance(error.value, RateLimitError)
    assert not gate._deadlines


def test_shared_limiter_coordinates_clients_and_does_not_retry_writes():
    clock = Clock()
    gate = limiter(clock)
    seen = []

    def transport(request):
        seen.append((clock.now, request.url.path))
        if len(seen) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(transport)) as http:
        token = jwt("same-account")
        a = Bot(token, base_url="https://example.test", client=http, limiter=gate)
        b = Bot(token, base_url="https://example.test", client=http, limiter=gate)
        with pytest.raises(RateLimitError):
            a.send_message("a", "hello")
        assert len(seen) == 1
        b.send_message("a", "hello")
    assert [t for t, _ in seen] == [0, 5]


def test_wait_rechecks_new_server_cooldown():
    clock = Clock()
    gate = limiter(clock, min_interval=1.2)
    gate.acquire("GET", "/api/a")
    original_sleep = clock.sleep
    updated = False

    def sleep(seconds):
        nonlocal updated
        original_sleep(seconds)
        if not updated:
            updated = True
            with pytest.raises(RateLimitError):
                gate.observe(
                    httpx.Response(
                        429,
                        headers={
                            "Retry-After": "10",
                            "X-RateLimit-Scope": "global_flood",
                        },
                    ),
                    "GET",
                    "/api/a",
                )

    gate._sleep = sleep
    gate.acquire("GET", "/api/b")
    assert clock.now == pytest.approx(11.2)


@pytest.mark.parametrize("scope", ["new_recipients_hour", "new_recipients_day"])
@pytest.mark.parametrize("target", ["chats/new/messages", "users/new/messages"])
def test_new_recipient_cooldown_does_not_block_existing_correspondence(scope, target):
    clock = Clock()
    gate = limiter(clock)
    path = "/api/v1/messenger/" + target
    with pytest.raises(RateLimitError):
        gate.observe(
            httpx.Response(
                429, headers={"Retry-After": "3600", "X-RateLimit-Scope": scope}
            ),
            "POST",
            path,
        )
    gate.acquire("POST", "/api/v1/messenger/chats/existing/messages")
    assert clock.now == 0
    gate.acquire("GET", path)
    assert clock.now == 0
    with pytest.raises(RateLimitError) as error:
        gate.check("POST", path + "?ignored=1")
    assert error.value.scope == scope and error.value.locally_blocked
    gate.acquire("POST", path)
    assert clock.now == 3600


SEND = "/api/v1/messenger/chats/a/messages"


BUCKETS = [
    ("POST", SEND, 4, 2.1),
    ("PATCH", "/api/v1/messenger/chats/a/messages/x", 4, 6.2),
    ("PUT", "/api/v1/messenger/chats/a/messages/x/reactions", 12, 1.1),
    ("POST", "/api/v1/messenger/chats/a/messages/delete-for-me", 8, 3.2),
]


@pytest.mark.parametrize("method,path,burst,interval", BUCKETS)
def test_burst_is_spent_without_waiting_then_one_token_per_interval(
    method, path, burst, interval
):
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    for _ in range(burst):
        gate.acquire(method, path)
    assert clock.now == 0 and clock.sleeps == []
    for turn in range(1, 4):
        gate.acquire(method, path)
        assert clock.now == pytest.approx(turn * interval)
    assert clock.sleeps == pytest.approx([interval] * 3)


def test_cost_above_burst_waits_for_full_bucket_then_goes_into_debt():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    gate.acquire("POST", SEND)
    gate.acquire("POST", SEND)
    gate.acquire("POST", SEND, cost=6)
    assert clock.now == pytest.approx(2 * 2.1)
    gate.acquire("POST", SEND)
    assert clock.now == pytest.approx(2 * 2.1 + 3 * 2.1)


def test_milliseconds_retry_after_is_not_rounded_up_and_gives_one_token():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    with pytest.raises(RateLimitError) as error:
        gate.observe(
            httpx.Response(
                429,
                headers={
                    "X-RateLimit-Retry-After-Ms": "54",
                    "X-RateLimit-Scope": "chat",
                },
            ),
            "POST",
            SEND,
        )
    assert error.value.retry_after_seconds == 1
    times = []
    for _ in range(3):
        gate.acquire("POST", SEND)
        times.append(clock.now)
    assert times == pytest.approx([0.054, 0.054 + 2.1, 0.054 + 4.2])


def test_429_empties_bucket_that_still_looked_full():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    gate.acquire("POST", SEND)
    with pytest.raises(RateLimitError):
        gate.observe(httpx.Response(429, headers={"Retry-After": "2"}), "POST", SEND)
    clock.now += 2
    gate.acquire("POST", SEND)
    assert clock.sleeps == []
    gate.acquire("POST", SEND)
    assert clock.sleeps == pytest.approx([2.1])


def test_concurrent_callers_never_exceed_burst_per_interval():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    grants = []
    spend = gate._bucket_spend

    def record(key, now, cost):
        grants.append(now)
        spend(key, now, cost)

    gate._bucket_spend = record
    barrier = threading.Barrier(12)

    def run(_):
        barrier.wait(timeout=5)
        gate.acquire("POST", SEND)

    with ThreadPoolExecutor(12) as pool:
        list(pool.map(run, range(12)))
    grants.sort()
    assert len(grants) == 12
    assert grants[3] == 0 and grants[4] > 0
    for first, later in zip(grants, grants[4:], strict=False):
        assert later - first >= 2.1 - 1e-6
    assert clock.now >= 8 * 2.1 - 1e-6


ROOT = "/api/v1/messenger/"


def send_to(chat):
    return f"{ROOT}chats/{chat}/messages"


def too_many(seconds="8", **headers):
    return httpx.Response(429, headers={"Retry-After": seconds, **headers})


def test_two_accounts_in_one_chat_are_independent_but_share_the_ip_budget():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    for _ in range(4):
        gate.acquire("POST", send_to("a"), account="one")
        gate.acquire("POST", send_to("a"), account="two")
    assert clock.now == 0 and clock.sleeps == []
    gate.acquire("POST", send_to("a"), account="one")
    assert clock.sleeps == pytest.approx([2.1])

    clock = Clock()
    gate = limiter(clock, min_interval=0)
    for turn in range(80):
        gate.acquire("POST", send_to(f"c{turn}"), account="one" if turn % 2 else "two")
    assert clock.now == 0
    gate.acquire("POST", send_to("fresh"), account="one")
    assert clock.now == pytest.approx(60)


def test_429_on_send_empties_only_that_chat_and_account():
    clock = Clock()
    gate = limiter(clock, min_interval=0)
    with pytest.raises(RateLimitError):
        gate.observe(
            too_many(**{"X-RateLimit-Scope": "chat"}),
            "POST",
            send_to("a"),
            account="one",
        )
    gate.acquire("POST", send_to("b"), account="one")
    gate.acquire("POST", send_to("a"), account="two")
    gate.acquire("POST", f"{ROOT}users/a/messages", account="one")
    gate.acquire("PUT", f"{ROOT}chats/a/messages/x/reactions", account="one")
    assert clock.now == 0
    gate.acquire("POST", send_to("a"), account="one")
    assert clock.now == 8
