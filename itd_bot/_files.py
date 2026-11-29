"""Internal streamed uploads, downloads and media preparation."""

from __future__ import annotations

import mimetypes
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

from ._transport import _id, _Transport
from .errors import ProtocolError
from .schemas import FileLinksResponse, UploadFinalizeResponse


def upload_file(
    transport: _Transport,
    source: str | os.PathLike[str] | bytes,
    *,
    filename: str | None = None,
    mime: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> UploadFinalizeResponse:
    """Upload bytes or a local file using the messenger's multipart-by-chunk protocol."""
    import io

    stream = io.BytesIO(source) if isinstance(source, bytes) else open(source, "rb")
    try:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(0)
        if not 0 < size <= 2 * 1024**3:
            raise ValueError("file size must be between 1 byte and 2 GiB")
        if filename is None and not isinstance(source, bytes):
            filename = Path(source).name
        mime = (
            mime
            or mimetypes.guess_type(filename or "")[0]
            or "application/octet-stream"
        )
        part_size = 5 * 1024 * 1024
        count = (size + part_size - 1) // part_size
        initial = transport.request(
            "POST",
            "/media/upload/init",
            json={"mime": mime, "size": size, "totalParts": count},
        )
        if (
            not isinstance(initial, dict)
            or not isinstance(initial.get("uploadId"), str)
            or not initial["uploadId"]
        ):
            raise ProtocolError("Invalid upload initialization response")
        upload_id = _id(initial["uploadId"])
        sent = 0
        for index in range(count):
            expected = min(part_size, size - sent)
            part = stream.read(expected)
            if len(part) != expected:
                raise OSError("file changed or could not be read during upload")
            transport.api_request(
                "PUT",
                f"/api/v1/messenger/media/upload/{upload_id}/part/{index}",
                content=part,
                headers={"Content-Type": "application/octet-stream"},
                raw=True,
            )
            sent += len(part)
            if on_progress is not None:
                on_progress(sent, size)
        body = dict(metadata or {})
        if filename is not None:
            body["filename"] = filename
        result = transport.request(
            "POST", f"/media/upload/{upload_id}/finalize", json=body
        )
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("fileId"), str)
            or not result["fileId"]
        ):
            raise ProtocolError("Invalid upload finalization response")
        return cast(UploadFinalizeResponse, result)
    finally:
        stream.close()


def prepare_photo_source(
    source: str | os.PathLike[str] | bytes,
    filename: str | None,
    metadata: Mapping[str, Any] | None,
) -> tuple[bytes, str | None, str, dict[str, Any]]:
    from .media import prepare_photo

    original_name = filename or (
        Path(source).name if not isinstance(source, bytes) else None
    )
    data, prepared_name, dimensions = prepare_photo(source)
    is_gif = data.startswith((b"GIF87a", b"GIF89a"))
    name = prepared_name
    if original_name:
        name = original_name if is_gif else Path(original_name).stem + ".jpg"
    return (
        data,
        name,
        "image/gif" if is_gif else "image/jpeg",
        {**dimensions, **(metadata or {})},
    )


@contextmanager
def prepare_video(source: str | os.PathLike[str] | bytes) -> Iterator[tuple[Path, str]]:
    import shutil
    import subprocess
    import tempfile

    executable = shutil.which("ffmpeg")
    if executable is None:
        raise RuntimeError("Video compression requires ffmpeg in PATH")
    if not isinstance(source, bytes) and not Path(source).is_file():
        raise FileNotFoundError(source)
    try:
        with tempfile.TemporaryDirectory(prefix="itd-video-") as directory:
            if isinstance(source, bytes):
                input_path = Path(directory) / "input"
                input_path.write_bytes(source)
            else:
                input_path = Path(source).resolve()
            output_path = Path(directory) / "video.mp4"
            subprocess.run(
                [
                    executable,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(input_path),
                    "-c:v",
                    "libx264",
                    "-crf",
                    "28",
                    "-preset",
                    "medium",
                    "-c:a",
                    "aac",
                    "-movflags",
                    "+faststart",
                    str(output_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            yield output_path, input_path.name
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("Video compression failed") from exc


def download_banner(
    transport: _Transport,
    url: str,
    destination: str | os.PathLike[str],
) -> Path:
    """Download a profile banner from ITD's CDN without sending authentication."""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "cdn.xn--d1ah4a.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or parsed.fragment
    ):
        raise ValueError("Banner URL must use the ITD CDN over HTTPS")
    return transport.download_banner(url, parsed.path, destination)


def create_file_session(transport: _Transport) -> None:
    """Create the short-lived browser file cookie in this client's cookie jar."""
    origin = urlsplit(transport.base_url)
    response = transport.api_request(
        "POST",
        "/api/v1/messenger/browser-file-session",
        raw=True,
        headers={"Origin": f"{origin.scheme}://{origin.netloc}"},
    )
    if response.status_code != 204:
        raise ProtocolError("Unexpected file session response")


def download_file(
    transport: _Transport,
    links: FileLinksResponse,
    file_id: str,
    *,
    destination: str | os.PathLike[str] | None = None,
) -> bytes | Path:
    """Resolve a chat attachment and download it; destination streams to a new file."""
    if not isinstance(links, dict) or not isinstance(links.get("links"), list):
        raise ProtocolError("Invalid file links response")
    link = next(
        (
            entry.get("url")
            for entry in links["links"]
            if isinstance(entry, dict) and entry.get("fileId") == file_id
        ),
        None,
    )
    if not isinstance(link, str):
        raise ProtocolError("No link for requested file")
    base = urlsplit(transport.base_url)
    resolved = urlsplit(urljoin(transport.base_url + "/", link))
    if (
        resolved.scheme != base.scheme
        or resolved.netloc != base.netloc
        or resolved.username
        or resolved.password
        or resolved.fragment
        or not re.fullmatch(
            r"/v1/chat-files/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
            resolved.path,
        )
    ):
        raise ProtocolError("Unsupported or unexpected file URL")
    return transport.download(
        resolved, destination, lambda: create_file_session(transport)
    )
