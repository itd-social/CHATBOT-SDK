"""Internal HTTP request validation, read retries and response handling."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast
from urllib.parse import SplitResult, quote, urlsplit

import httpx

from .auth import RefreshSession, _claims
from .errors import ProtocolError, _api_error, _error_detail, _InvalidJSON
from .polling import backoff_delay, error_status, is_transient
from .rate_limits import RateLimiter, default_limiter

_log = logging.getLogger("itd_bot.client")
_NO_RETRY = "_itd_no_retry"


def _id(value: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise ValueError("ID must be a non-empty string")
    return quote(value, safe="")


class _Transport:
    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = "https://xn--d1ah4a.com",
        timeout: float = 30.0,
        client: httpx.Client | None = None,
        refresh_token: str | None = None,
        session_path: str | os.PathLike[Any] | None = ".itd-session.json",
        limiter: RateLimiter | None = None,
        get_retries: int = 2,
    ):
        if token is None and refresh_token is None:
            raise ValueError("A bearer token or refresh token is required")
        if token is not None and (not token or "\n" in token or "\r" in token):
            raise ValueError("A valid bearer token is required")
        parts = urlsplit(base_url)
        if (
            parts.scheme not in {"https", "http"}
            or not parts.netloc
            or parts.query
            or parts.fragment
        ):
            raise ValueError("base_url must be an http(s) origin or base path")
        if isinstance(get_retries, bool) or not isinstance(get_retries, int):
            raise ValueError("get_retries must be a non-negative integer")
        if get_retries < 0:
            raise ValueError("get_retries must be a non-negative integer")
        self._get_retries = get_retries
        self._token = token
        self.base_url = base_url.rstrip("/")
        if client is None:
            limits = httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=60.0,
            )
            try:
                self._client = httpx.Client(
                    http2=True, timeout=timeout, follow_redirects=False, limits=limits
                )
            except ImportError:
                self._client = httpx.Client(
                    timeout=timeout, follow_redirects=False, limits=limits
                )
        else:
            self._client = client
        self._owns_client = client is None
        self._account_lock = threading.Lock()
        self._account_cache: tuple[str, str | None, str] | None = None
        self._fallback_account: str | None = None
        self._rate_limits = (
            limiter
            if limiter is not None
            else default_limiter(f"{parts.scheme.lower()}://{parts.netloc.lower()}")
        )
        try:
            self._refresh_session = (
                RefreshSession(
                    refresh_token,
                    client=self._client,
                    base_url=self.base_url,
                    session_path=session_path,
                    access_token=token,
                    rate_limits=self._rate_limits,
                )
                if refresh_token is not None
                else None
            )
        except Exception:
            if self._owns_client:
                self._client.close()
            raise

    def _static_token(self) -> str:
        # Without a refresh session the constructor guarantees a bearer token.
        return cast(str, self._token)

    def _access_token(self) -> str:
        if self._refresh_session is not None:
            return self._refresh_session.get_access_token()
        return self._static_token()

    def _account_key(self, access_token: str) -> str:
        """Stable opaque account key for rate-limit buckets; never the token itself.

        Uses the account ID (JWT sub) the session or token carries, hashed;
        otherwise a random key unique to this instance.
        """
        session_subject = (
            self._refresh_session.subject if self._refresh_session else None
        )
        with self._account_lock:
            cached = self._account_cache
            if (
                cached is not None
                and cached[0] == access_token
                and cached[1] == session_subject
            ):
                return cached[2]
            subject = session_subject or _claims(access_token).get("sub")
            if isinstance(subject, str) and subject:
                digest = hashlib.sha256(b"itd-account:" + subject.encode("utf-8"))
                key = "sub:" + digest.hexdigest()[:24]
            else:
                if self._fallback_account is None:
                    self._fallback_account = "bot:" + uuid.uuid4().hex
                key = self._fallback_account
            self._account_cache = (access_token, session_subject, key)
            return key

    def _access_state(self) -> tuple[str, int]:
        if self._refresh_session is not None:
            return self._refresh_session.get_access_state()
        return self._static_token(), 0

    @property
    def refresh_count(self) -> int:
        return self._refresh_session.refresh_count if self._refresh_session else 0

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def set_token(self, token: str) -> None:
        if not token or "\n" in token or "\r" in token:
            raise ValueError("A valid bearer token is required")
        if self._refresh_session is not None:
            self._refresh_session.set_access_token(token)
        self._token = token

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Call a relative messenger endpoint."""
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError(
                "path must be a relative messenger endpoint starting with /"
            )
        return self.api_request(
            method, "/api/v1/messenger" + path, params=params, json=json
        )

    def _refresh_after_401(self, rejected: str, generation: int) -> str:
        assert self._refresh_session is not None
        try:
            return self._refresh_session.refresh_after_401(rejected, generation)
        except Exception as exc:
            # Refresh is a write: its failure must not trigger a GET retry.
            setattr(exc, _NO_RETRY, True)
            raise

    def api_request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        files: Any = None,
        headers: Mapping[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        """Call an API path on the configured origin, including experimental endpoints."""
        if (
            not path.startswith(("/api/", "/v1/"))
            or "?" in path
            or "#" in path
            or "\\" in path
            or any(part in {".", ".."} for part in path.split("/"))
            or "%" in path
            and any(
                part.lower() in {"%2e", "%2e%2e", ".%2e", "%2e."}
                for part in path.split("/")
            )
        ):
            raise ValueError(
                "path must be a safe /api/ or /v1/ path without query or fragment"
            )
        if sum(value is not None for value in (json, content, files)) > 1:
            raise ValueError("use only one of json, content or files")
        request_headers = dict(headers or {})
        if any(
            key.lower() in {"authorization", "host", "cookie"}
            for key in request_headers
        ):
            raise ValueError("authentication and host headers are managed by the SDK")
        retries = self._get_retries if method.upper() == "GET" else 0
        attempt = 0
        while True:
            try:
                return self._api_request_once(
                    method,
                    path,
                    params=params,
                    json=json,
                    content=content,
                    files=files,
                    headers=dict(request_headers),
                    raw=raw,
                )
            except Exception as exc:
                if (
                    attempt >= retries
                    or getattr(exc, _NO_RETRY, False)
                    or not is_transient(exc)
                ):
                    raise
                attempt += 1
                delay = backoff_delay(attempt, 0.5, 2.0)
                _log.warning(
                    "GET failed (%s, status %s); retry %d of %d in %.1f s",
                    type(exc).__name__,
                    error_status(exc),
                    attempt,
                    retries,
                    delay,
                )
                time.sleep(delay)

    def _api_request_once(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None,
        json: Any,
        content: bytes | None,
        files: Any,
        headers: dict[str, str],
        raw: bool,
    ) -> Any:
        cost = 1
        if (
            method.upper() == "POST"
            and path.endswith("/messages/forward")
            and isinstance(json, Mapping)
        ):
            message_ids = json.get("message_ids")
            if isinstance(message_ids, list):
                cost = max(1, len(message_ids))
        try:
            access_token, generation = self._access_state()
        except Exception as exc:
            # A scheduled refresh is a write too: do not repeat it with the GET.
            setattr(exc, _NO_RETRY, True)
            raise
        account = self._account_key(access_token)
        self._rate_limits.acquire(method, path, cost=cost, account=account)
        headers.update(
            {
                "Authorization": "Bearer " + access_token,
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        response = self._client.request(
            method,
            self.base_url + path,
            params=params,
            json=json,
            content=content,
            files=files,
            follow_redirects=False,
            headers=headers,
        )
        self._rate_limits.observe(response, method, path, account=account)
        if (
            response.status_code == 401
            and self._refresh_session is not None
            and files is None
            and not path.startswith("/api/v1/auth/")
        ):
            headers["Authorization"] = "Bearer " + self._refresh_after_401(
                access_token, generation
            )
            self._rate_limits.acquire(method, path, cost=cost, account=account)
            response = self._client.request(
                method,
                self.base_url + path,
                params=params,
                json=json,
                content=content,
                follow_redirects=False,
                headers=headers,
            )
            self._rate_limits.observe(response, method, path, account=account)
        if response.is_success and raw:
            return response
        try:
            data = response.json() if response.content else None
        except ValueError:
            if response.is_success:
                raise _InvalidJSON(response.content) from None
            data = None
        if not response.is_success:
            detail = _error_detail(data)
            raise _api_error(
                response.status_code,
                str(
                    detail.get("detail")
                    or detail.get("message")
                    or detail.get("title")
                    or "Request failed"
                ),
                code=detail.get("code"),
                errors=detail.get("errors") or detail.get("violations"),
                retry_after=response.headers.get("Retry-After"),
                response=data,
            )
        return data

    def download_banner(
        self, url: str, path: str, destination: str | os.PathLike[str]
    ) -> Path:
        target = Path(destination)
        with httpx.Client(
            follow_redirects=False, timeout=30.0, trust_env=False
        ) as client:
            self._rate_limits.acquire("GET", path)
            with client.stream("GET", url) as response:
                if response.status_code == 429:
                    response.read()
                    self._rate_limits.observe(response, "GET", path)
                response.raise_for_status()
                with target.open("xb") as output:
                    try:
                        for chunk in response.iter_bytes():
                            output.write(chunk)
                    except BaseException:
                        output.close()
                        target.unlink(missing_ok=True)
                        raise
        return target

    def download(
        self,
        resolved: SplitResult,
        destination: str | os.PathLike[str] | None,
        renew: Callable[[], None],
    ) -> bytes | Path:
        renew()
        access_token, generation = self._access_state()
        headers = {
            "Authorization": "Bearer " + access_token,
            "X-Requested-With": "XMLHttpRequest",
        }
        for attempt in range(2):
            self._rate_limits.acquire("GET", resolved.path)
            with self._client.stream(
                "GET", resolved.geturl(), headers=headers, follow_redirects=False
            ) as response:
                if (
                    response.status_code == 401
                    and attempt == 0
                    and self._refresh_session is not None
                ):
                    response.close()
                    self._refresh_session.refresh_after_401(access_token, generation)
                    renew()
                    headers["Authorization"] = "Bearer " + self._access_token()
                    continue
                if response.status_code == 429:
                    response.read()
                    self._rate_limits.observe(response, "GET", resolved.path)
                return _read_download(response, destination)
        raise ProtocolError("File download failed")


def _read_download(
    response: httpx.Response, destination: str | os.PathLike[str] | None
) -> bytes | Path:
    if not response.is_success:
        response.read()
        try:
            data = response.json()
        except ValueError:
            data = None
        detail = _error_detail(data)
        raise _api_error(
            response.status_code,
            str(
                detail.get("detail") or detail.get("message") or "File download failed"
            ),
            code=detail.get("code"),
            errors=detail.get("errors"),
            retry_after=response.headers.get("Retry-After"),
            response=data,
        )
    if destination is None:
        return response.read()
    target = Path(destination)

    with target.open("xb") as output:
        try:
            for chunk in response.iter_bytes():
                output.write(chunk)
        except BaseException:
            output.close()
            target.unlink(missing_ok=True)
            raise
    return target
