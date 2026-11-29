import pytest

from itd_bot.rate_limits import RateLimitConfig, RateLimiter


@pytest.fixture(autouse=True)
def no_live_websocket(monkeypatch):
    import websocket

    attempts = []

    def blocked(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Use a fake WebSocket in tests")

    monkeypatch.setattr(websocket, "create_connection", blocked)
    yield
    assert not attempts, "A test attempted a real WebSocket connection"


@pytest.fixture(autouse=True)
def isolate_legacy_rate_limits(request, monkeypatch):
    """Keep transport tests independent of wall-clock pacing and shared clients."""
    if request.module.__name__.endswith("test_request_pacing"):
        return
    monkeypatch.setattr(
        "itd_bot._transport.default_limiter",
        lambda origin: RateLimiter(RateLimitConfig(enabled=False, wait=False)),
    )
