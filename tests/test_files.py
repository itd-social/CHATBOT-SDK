from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import ANY

import httpx
import pytest
from helpers import (
    API,
    FAR_FUTURE,
    Transport,
    httpx_namespace,
    jwt,
    sent_json,
)

from itd_bot import (
    APIError,
    Bot,
    ProtocolError,
    _files,
    _transport,
)


def test_chunked_file_and_send():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/init"):
            assert json.loads(request.content) == {
                "mime": "application/octet-stream",
                "size": 5242883,
                "totalParts": 2,
            }
            return httpx.Response(200, json={"uploadId": "up"})
        if "/part/" in request.url.path:
            return httpx.Response(204)
        if request.url.path.endswith("/finalize"):
            assert json.loads(request.content) == {"filename": "test.bin"}
            return httpx.Response(200, json={"fileId": "file-1"})
        if request.url.path.endswith("/messages"):
            assert json.loads(request.content)["attachments"] == ["file-1"]
            return httpx.Response(200, json={"message_id": "sent"})
        raise AssertionError(request.url)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot("token", base_url="https://example.test", client=client)
        progress = []
        assert bot.send_file(
            "chat",
            b"x" * 5242883,
            filename="test.bin",
            on_progress=lambda a, b: progress.append((a, b)),
        ) == {"message_id": "sent"}
        assert [len(x[2]) for x in seen if "/part/" in x[1]] == [5242880, 3]
        assert progress == [(5242880, 5242883), (5242883, 5242883)]


FILE_ID = "01234567-89ab-cdef-0123-456789abcdef"


def test_download_uses_link_session_cookie_and_stream(tmp_path):
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/file-links"):
            return httpx.Response(
                200,
                json={
                    "links": [
                        {
                            "fileId": FILE_ID,
                            "url": f"/v1/chat-files/{FILE_ID}?version=1",
                        }
                    ]
                },
            )
        if req.url.path.endswith("/browser-file-session"):
            assert req.headers["origin"] == "https://example.test"
            return httpx.Response(
                204, headers={"set-cookie": "file_session=abc; Path=/; Secure"}
            )
        assert req.url.params["version"] == "1"
        assert "file_session=abc" in req.headers["cookie"]
        return httpx.Response(200, content=b"file contents")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bot = Bot("secret", base_url="https://example.test", client=client)
        target = tmp_path / "file.bin"
        assert bot.download_file("chat", FILE_ID, destination=target) == target
        assert target.read_bytes() == b"file contents"
        with pytest.raises(FileExistsError):
            bot.download_file("chat", FILE_ID, destination=target)
        assert bot.download_file("chat", FILE_ID) == b"file contents"
        assert calls[:3] == [
            "/api/v1/messenger/chats/chat/file-links",
            "/api/v1/messenger/browser-file-session",
            f"/v1/chat-files/{FILE_ID}",
        ]


def make_client(captured):
    def handler(req):
        if req.url.path.endswith("/init"):
            captured["init"] = json.loads(req.content)
            return httpx.Response(200, json={"uploadId": "upload"})
        if "/part/" in req.url.path:
            captured.setdefault("parts", []).append(req.content)
            return httpx.Response(204)
        if req.url.path.endswith("/finalize"):
            captured["finalize"] = json.loads(req.content)
            return httpx.Response(200, json={"fileId": "file"})
        if req.url.path.endswith("/messages"):
            captured["message"] = json.loads(req.content)
            return httpx.Response(200, json={"message_id": "sent"})
        if req.url.path.endswith("/read"):
            return httpx.Response(204)
        raise AssertionError(req.url.path)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_photo_compression_and_uncompressed(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    path = tmp_path / "picture.png"
    Image.new("RGBA", (2000, 1000), (255, 0, 0, 100)).save(path)
    original = path.read_bytes()
    for compress in (False, True):
        sent = {}
        with make_client(sent) as client:
            bot = Bot("token", base_url="https://example.test", client=client)
            bot.send_photo("chat", path, caption="hello", compress=compress)
        data = b"".join(sent["parts"])
        assert sent["message"]["text"] == "hello"
        if compress:
            assert sent["init"]["mime"] == "image/jpeg"
            assert sent["finalize"] == {
                "filename": "picture.jpg",
                "width": 1920,
                "height": 960,
            }
            assert Image.open(io.BytesIO(data)).format == "JPEG"
        else:
            assert sent["init"]["mime"] == "image/png"
            assert data == original
            assert sent["finalize"] == {"filename": "picture.png"}


PART = 5 * 1024 * 1024


DOWNLOAD_ID = "01234567-89ab-cdef-0123-456789abcdef"


FFMPEG = "/fictional/bin/ffmpeg"


def upload_handler(*, init=None, part=None, finalize=None, message=None):
    """Answer every step of the multipart upload and the final message."""

    def handler(request):
        path = request.url.path
        if path.endswith("/media/upload/init"):
            return init or httpx.Response(200, json={"uploadId": "upload-1"})
        if "/part/" in path:
            return part or httpx.Response(204)
        if path.endswith("/finalize"):
            return finalize or httpx.Response(200, json={"fileId": "file-1"})
        if path.endswith("/messages"):
            return message or httpx.Response(200, json={"message_id": "msg-1"})
        raise AssertionError(f"unexpected {request.method} {path}")

    return handler


def upload_bot(**handlers):
    transport = Transport(default=upload_handler(**handlers))
    return transport, transport.bot()


def only(transport, suffix):
    return [r for r in transport.requests if r.url.path.endswith(suffix)]


class FakeStream:
    """File object that reports ``size`` bytes but can end early (``limit``)."""

    def __init__(self, size, *, limit=None):
        self.size, self.limit = size, size if limit is None else limit
        self.pos = 0
        self.closed = False

    def seek(self, offset, whence=os.SEEK_SET):
        self.pos = self.size + offset if whence == os.SEEK_END else offset

    def tell(self):
        return self.pos

    def read(self, count):
        count = max(0, min(count, self.limit - self.pos))
        self.pos += count
        return b"x" * count

    def close(self):
        self.closed = True


def use_stream(monkeypatch, stream):
    monkeypatch.setattr(_files, "open", lambda *a, **k: stream, raising=False)


@pytest.mark.parametrize(
    "payload",
    [None, ["upload-1"], {}, {"uploadId": ""}, {"uploadId": 5}, {"uploadId": None}],
    ids=["null", "list", "empty", "empty-id", "int-id", "null-id"],
)
def test_invalid_upload_init_response_sends_no_data(payload):
    transport, bot = upload_bot(init=httpx.Response(200, json=payload))
    with pytest.raises(ProtocolError, match="initialization"):
        bot.upload_file(b"data")
    assert len(transport.requests) == 1


def test_failed_part_stops_the_upload_and_closes_the_file(monkeypatch, tmp_path):
    stream = FakeStream(10)
    use_stream(monkeypatch, stream)
    transport, bot = upload_bot(part=httpx.Response(500, json={}))
    with pytest.raises(APIError):
        bot.upload_file(tmp_path / "a.bin")
    assert only(transport, "/finalize") == [] and stream.closed


def test_progress_is_reported_per_part_and_parts_are_sent_in_order():
    data = b"a" * PART + b"bcd"
    transport, bot = upload_bot()
    seen = []
    bot.upload_file(data, on_progress=lambda sent, size: seen.append((sent, size)))
    assert seen == [(PART, PART + 3), (PART + 3, PART + 3)]
    init, first, second, finalize = transport.requests
    assert sent_json(init) == {
        "mime": "application/octet-stream",
        "size": PART + 3,
        "totalParts": 2,
    }
    assert first.url.path.endswith("/part/0") and len(first.content) == PART
    assert second.url.path.endswith("/part/1") and second.content == b"bcd"
    assert first.method == second.method == "PUT"
    assert first.headers["content-type"] == "application/octet-stream"
    assert sent_json(finalize) == {}


class FakeFfmpeg:
    """Replacement for ``subprocess.run`` that never starts a process."""

    def __init__(self, *, error=None):
        self.error, self.calls, self.input_bytes = error, [], None

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        self.input_bytes = Path(argv[argv.index("-i") + 1]).read_bytes()
        if self.error is not None:
            raise self.error
        Path(argv[-1]).write_bytes(b"compressed")

    @property
    def work_dir(self):
        return Path(self.calls[0][0][-1]).parent


@pytest.fixture
def ffmpeg(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: FFMPEG)
    fake = FakeFfmpeg()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def test_video_bytes_are_compressed_from_a_temp_file_and_sent_as_mp4(ffmpeg):
    transport, bot = upload_bot()
    bot.send_video(
        "chat-1",
        b"raw-video",
        caption="clip",
        compress=True,
        filename="clip.mov",
        mime="video/x-ignored",
        reply_to_id="msg-0",
    )
    ((argv, kwargs),) = ffmpeg.calls
    assert argv[0] == FFMPEG
    assert {"-nostdin", "-y", "libx264", "aac", "+faststart"} <= set(argv)
    assert kwargs["check"] is True
    assert ffmpeg.input_bytes == b"raw-video"
    assert not ffmpeg.work_dir.exists()
    assert sent_json(only(transport, "/init")[0])["mime"] == "video/mp4"
    assert sent_json(only(transport, "/init")[0])["size"] == len(b"compressed")
    assert sent_json(only(transport, "/finalize")[0])["filename"] == "clip.mp4"
    assert only(transport, "/part/0")[0].content == b"compressed"
    assert sent_json(only(transport, "/messages")[0]) == {
        "text": "clip",
        "reply_to_id": "msg-0",
        "attachments": ["file-1"],
        "client_message_id": ANY,
    }


def links(url=f"/v1/chat-files/{DOWNLOAD_ID}", file_id=DOWNLOAD_ID):
    return httpx.Response(200, json={"links": [{"fileId": file_id, "url": url}]})


def session_cookie():
    return httpx.Response(204)


def download_script(*file_responses, url=f"/v1/chat-files/{DOWNLOAD_ID}"):
    return Transport(links(url), session_cookie(), *file_responses)


def refresh_response(access):
    return httpx.Response(200, json={"accessToken": access})


def test_second_401_after_refresh_is_reported_without_another_refresh():
    new = jwt("alice", FAR_FUTURE + 1)
    transport = download_script(
        httpx.Response(401, json={}),
        refresh_response(new),
        session_cookie(),
        httpx.Response(401, json={"error": {"code": "NO_AUTH"}}),
    )
    bot = transport.bot(
        token=jwt("alice"), refresh_token="fictional-seed", session_path=None
    )
    with pytest.raises(APIError) as info:
        bot.download_file("chat-1", DOWNLOAD_ID)
    assert (info.value.status, info.value.code) == (401, "NO_AUTH")
    assert transport.paths.count("/api/v1/auth/refresh") == 1


def test_dropped_connection_removes_the_partial_file(tmp_path):
    def broken():
        yield b"partial"
        raise httpx.ReadError("connection reset")

    transport = download_script(httpx.Response(200, content=broken()))
    target = tmp_path / "out.bin"
    with pytest.raises(httpx.ReadError):
        transport.bot().download_file("chat-1", DOWNLOAD_ID, destination=target)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_existing_destination_is_never_overwritten_or_removed(tmp_path):
    target = tmp_path / "out.bin"
    target.write_bytes(b"precious")
    transport = download_script(httpx.Response(200, content=b"new-data"))
    with pytest.raises(FileExistsError):
        transport.bot().download_file("chat-1", DOWNLOAD_ID, destination=target)
    assert target.read_bytes() == b"precious"


@pytest.mark.parametrize(
    "url",
    [
        f"https://evil.test/v1/chat-files/{DOWNLOAD_ID}",
        f"http://example.test/v1/chat-files/{DOWNLOAD_ID}",
        f"https://example.test:8443/v1/chat-files/{DOWNLOAD_ID}",
        f"https://user:pass@example.test/v1/chat-files/{DOWNLOAD_ID}",
        f"https://example.test/v1/chat-files/{DOWNLOAD_ID}#fragment",
        f"//evil.test/v1/chat-files/{DOWNLOAD_ID}",
        "/v1/chat-files/not-a-uuid",
        f"/v1/chat-files/{DOWNLOAD_ID}/extra",
        f"/v1/chat-files/{DOWNLOAD_ID}%2F..%2Fsecret",
        "/v1/chat-files/",
        f"{API}/chats/chat-1/file-links",
    ],
    ids=[
        "other-host",
        "other-scheme",
        "other-port",
        "userinfo",
        "fragment",
        "protocol-relative",
        "not-a-uuid",
        "extra-segment",
        "encoded-traversal",
        "no-id",
        "other-route",
    ],
)
def test_unexpected_file_url_is_refused_before_any_credentials_are_sent(url):
    transport = Transport(links(url))
    with pytest.raises(ProtocolError, match="Unsupported or unexpected"):
        transport.bot().download_file("chat-1", DOWNLOAD_ID)
    assert len(transport.requests) == 1


BANNER = "https://cdn.xn--d1ah4a.com/banners/banner-1.jpg"


def use_cdn(monkeypatch, cdn):
    """Route the banner downloader's own HTTP client to ``cdn``."""
    created = []

    def factory(**kwargs):
        created.append(kwargs)
        return httpx.Client(transport=httpx.MockTransport(cdn), **kwargs)

    monkeypatch.setattr(_transport, "httpx", httpx_namespace(Client=factory))
    return created


def test_banner_is_fetched_without_credentials_proxies_or_redirects(
    monkeypatch, tmp_path
):
    cdn = Transport(httpx.Response(200, content=b"image-bytes"))
    created = use_cdn(monkeypatch, cdn)
    own = Transport()
    target = tmp_path / "banner.jpg"
    url = "https://cdn.xn--d1ah4a.com:443/banners/banner-1.jpg"
    assert own.bot().download_banner(url, target) == target
    assert target.read_bytes() == b"image-bytes"
    (request,) = cdn.requests
    assert "authorization" not in request.headers and "cookie" not in request.headers
    assert created[0]["trust_env"] is False and created[0]["follow_redirects"] is False
    assert own.requests == []


def test_banner_redirect_is_not_followed(monkeypatch, tmp_path):
    cdn = Transport(
        httpx.Response(302, headers={"Location": "https://evil.test/banner.jpg"})
    )
    use_cdn(monkeypatch, cdn)
    target = tmp_path / "banner.jpg"
    with pytest.raises((httpx.HTTPStatusError, APIError)):
        Transport().bot().download_banner(BANNER, target)
    assert len(cdn.requests) == 1 and not target.exists()
