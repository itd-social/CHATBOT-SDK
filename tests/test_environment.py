from __future__ import annotations

import builtins
import os
import traceback
from dataclasses import fields

import httpx
import pytest
from helpers import BASE, Transport

from itd_bot import Bot, Dispatcher, RateLimitConfig


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr(
        os,
        "environ",
        {key: value for key, value in os.environ.items() if not key.startswith("ITD_")},
    )


def test_token_is_read_lazily_and_never_appears_in_options_or_repr(monkeypatch, caplog):
    secret = "fictional-private-access-token"
    monkeypatch.setenv("ITD_TOKEN", secret)
    transport = Transport(httpx.Response(200, json={"chats": []}))
    bot = Bot.from_env(client=transport.client(), base_url=BASE)
    assert transport.requests == []
    assert bot.poll_options == {} and bot.dispatcher_options == {}
    assert secret not in repr(bot) + repr(bot.poll_options) + repr(
        bot.dispatcher_options
    )
    assert bot.get_chats() == {"chats": []}
    assert transport.requests[0].headers["Authorization"] == "Bearer " + secret
    assert secret not in caplog.text


def test_explicit_credentials_and_session_override_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("ITD_TOKEN", "invalid\nfictional-env-token")
    monkeypatch.setenv("ITD_REFRESH_TOKEN", "invalid\nfictional-refresh")
    monkeypatch.setenv("ITD_SESSION_PATH", str(tmp_path / "unused.json"))
    transport = Transport(httpx.Response(200, json={}))
    bot = Bot.from_env(
        token="fictional-override",
        refresh_token=None,
        session_path=None,
        client=transport.client(),
        base_url=BASE,
    )
    bot.get_chats()
    assert transport.requests[0].headers["Authorization"] == "Bearer fictional-override"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["blocking", "background", "batch", "off"])
def test_settings_are_copied_and_explicitly_forwarded(mode, monkeypatch):
    for name, value in {
        "ITD_TOKEN": "fictional-token",
        "ITD_WORKERS": "3",
        "ITD_POLL_INTERVAL": "5.5",
        "ITD_READ_MODE": mode,
    }.items():
        monkeypatch.setenv(name, value)
    bot = Bot.from_env(client=Transport().client())
    assert bot.poll_options == {"workers": 3, "interval": 5.5}
    assert bot.dispatcher_options == {"read_mode": mode}
    options = bot.poll_options
    options["workers"] = 99
    bot.dispatcher_options.clear()
    assert bot.poll_options["workers"] == 3 and bot.dispatcher_options == {
        "read_mode": mode
    }
    calls = []
    monkeypatch.setattr(
        bot, "poll", lambda since, handler, **kwargs: calls.append(kwargs)
    )
    router = Dispatcher(bot, self_user_id="self", **bot.dispatcher_options)
    router.run_polling(0, handle_signals=False, **bot.poll_options)
    assert calls == [{"workers": 3, "interval": 5.5}]


RATE_VALUES = {
    "enabled": ("false", False),
    "wait": (" False ", False),
    "requests_per_minute": ("17", 17),
    "min_interval": ("0.25", 0.25),
    "send_interval": ("1.5", 1.5),
    "reaction_interval": ("0", 0.0),
    "edit_interval": ("3", 3.0),
    "delete_for_me_interval": ("4", 4.0),
    "send_burst": ("5", 5),
    "edit_burst": ("2", 2),
    "reaction_burst": ("7", 7),
    "delete_for_me_burst": ("9", 9),
}


@pytest.mark.parametrize("field", RATE_VALUES)
def test_every_rate_field_uses_its_existing_type(field, monkeypatch):
    value, expected = RATE_VALUES[field]
    monkeypatch.setenv("ITD_TOKEN", "fictional-token")
    monkeypatch.setenv("ITD_RATE_" + field.upper(), value)
    bot = Bot.from_env(client=Transport().client())
    assert getattr(bot._transport.limiter.config, field) == expected
    assert set(RATE_VALUES) == {item.name for item in fields(RateLimitConfig)}


@pytest.mark.parametrize(
    "name,value",
    [
        ("ITD_WORKERS", "fictional-private-value"),
        ("ITD_WORKERS", "0"),
        ("ITD_WORKERS", "1.5"),
        ("ITD_POLL_INTERVAL", "fictional-private-value"),
        ("ITD_POLL_INTERVAL", "nan"),
        ("ITD_POLL_INTERVAL", "inf"),
        ("ITD_POLL_INTERVAL", "-1"),
        ("ITD_POLL_INTERVAL", "0"),
        ("ITD_READ_MODE", "fictional-private-value"),
        ("ITD_RATE_ENABLED", "fictional-private-value"),
        ("ITD_RATE_REQUESTS_PER_MINUTE", "0"),
        ("ITD_RATE_SEND_BURST", "-1"),
        ("ITD_RATE_MIN_INTERVAL", "-1"),
        ("ITD_RATE_SEND_INTERVAL", "nan"),
    ],
)
def test_bad_settings_fail_safely_before_client_creation(
    name, value, monkeypatch, caplog
):
    monkeypatch.setenv("ITD_TOKEN", "fictional-private-access")
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        "itd_bot._transport.httpx.Client",
        lambda **kwargs: pytest.fail("client created too early"),
    )
    with pytest.raises(ValueError, match=name) as caught:
        Bot.from_env()
    rendered = (
        "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
        + caplog.text
    )
    assert "fictional-private-access" not in rendered
    if value == "fictional-private-value":
        assert value not in rendered


def test_sdk_does_not_load_dotenv_automatically(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ITD_TOKEN=fictional-file-token\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Set ITD_TOKEN"):
        Bot.from_env(client=Transport().client())
    original = builtins.__import__

    def no_dotenv(name, *args, **kwargs):
        if name == "dotenv" or name.startswith("dotenv."):
            pytest.fail("SDK imported dotenv")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_dotenv)
    monkeypatch.setenv("ITD_TOKEN", "fictional-env-token")
    assert Bot.from_env(client=Transport().client()).poll_options == {}


def test_real_dotenv_is_explicit_and_system_environment_wins(monkeypatch, tmp_path):
    pytest.importorskip("dotenv")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "ITD_TOKEN=fictional-file-token\nITD_WORKERS=3\nITD_READ_MODE=off\nITD_POLL_INTERVAL=5\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ITD_TOKEN", "fictional-system-token")
    transport = Transport(httpx.Response(200, json={"id": "self", "username": "bot"}))
    dotenv = pytest.importorskip("dotenv")
    dotenv.load_dotenv(".env", override=False)
    with Bot.from_env(client=transport.client(), base_url=BASE) as bot:
        dispatcher = Dispatcher.from_bot(bot, **bot.dispatcher_options)
        assert dispatcher.read_mode == "off"
        assert bot.poll_options == {"workers": 3, "interval": 5.0}
    assert (
        transport.requests[0].headers["Authorization"]
        == "Bearer fictional-system-token"
    )
