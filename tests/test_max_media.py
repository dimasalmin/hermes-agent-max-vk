from __future__ import annotations

import pytest
import httpx
import asyncio
import threading
from unittest.mock import AsyncMock
from io import BytesIO
from types import SimpleNamespace
from PIL import Image

import plugins.max.adapter as max_adapter_module
from plugins.max.adapter import _build_message_event
from plugins.max.adapter import standalone_send
from plugins.max.client import DEFAULT_MEDIA_MAX_BYTES, MaxApiError, MaxClient
from plugins.max.rate_limit import MAX_ATTACHMENT_SIZE
from plugins.max.models import MaxMessage
from plugins.max.media import (
    MaxAttachment,
    attachment_from_payload,
    is_allowed_media_url,
    media_type_for_file,
    mime_type_for_file,
    validate_image_dimensions,
)


def _png_bytes(width: int = 1, height: int = 1) -> bytes:
    output = BytesIO()
    Image.new("RGB", (width, height)).save(output, format="PNG")
    return output.getvalue()


def test_attachment_from_payload_extracts_nested_url_and_filename() -> None:
    attachment = attachment_from_payload(
        {
            "type": "image",
            "payload": {
                "url": "https://iu.oneme.ru/attachments/photo-123.png?sig=secret",
                "filename": "screen.png",
                "mime_type": "image/png",
            },
        }
    )

    assert attachment == MaxAttachment(
        kind="image",
        url="https://iu.oneme.ru/attachments/photo-123.png?sig=secret",
        filename="screen.png",
        mime_type="image/png",
    )


def test_attachment_from_payload_normalizes_voice_to_audio() -> None:
    attachment = attachment_from_payload(
        {
            "type": "voice",
            "payload": {"url": "https://vu.okcdn.ru/voice.ogg"},
        }
    )

    assert attachment is not None
    assert attachment.kind == "audio"
    assert attachment.filename == "voice.ogg"


@pytest.mark.parametrize("kind", ["audio", "voice"])
def test_max_spoken_audio_reaches_native_voice_handler(kind) -> None:
    message = MaxMessage.from_update({"update_type": "message_created", "message": {
        "sender": {"user_id": 123}, "recipient": {"chat_id": 456, "chat_type": "dialog"},
        "body": {"mid": "spoken-audio", "text": "", "attachments": [
            {"type": kind, "payload": {"url": "https://maxvd1.okcdn.ru/speech.ogg"}}]},
    }})
    assert message is not None
    assert max_adapter_module._message_type(message) == max_adapter_module.MessageType.VOICE


def test_audio_sent_as_document_does_not_trigger_stt() -> None:
    message = MaxMessage.from_update({"update_type": "message_created", "message": {
        "sender": {"user_id": 123}, "recipient": {"chat_id": 456, "chat_type": "dialog"},
        "body": {"mid": "audio-file", "text": "", "attachments": [
            {"type": "file", "filename": "music.mp3", "payload": {"url": "https://fd.oneme.ru/music.mp3"}}]},
    }})
    assert message is not None
    assert max_adapter_module._message_type(message) == max_adapter_module.MessageType.DOCUMENT


def test_video_download_ignores_thumbnail_before_playback_urls() -> None:
    info = {"thumbnail": {"url": "https://i.oneme.ru/preview.jpg"},
            "urls": {"hls": "https://vu.okcdn.ru/master.m3u8", "mp4_720": "https://vu.okcdn.ru/video.mp4"}}
    assert max_adapter_module._find_download_url(info) == "https://vu.okcdn.ru/video.mp4"


@pytest.mark.parametrize("info", [
    {"thumbnail": {"url": "https://i.oneme.ru/preview.jpg"}, "urls": None},
    {"urls": {"hls": "https://vu.okcdn.ru/master.m3u8"}},
])
def test_video_download_does_not_cache_thumbnail_or_playlist_as_mp4(info) -> None:
    assert max_adapter_module._find_download_url(info) is None


@pytest.mark.asyncio
async def test_missing_message_update_is_diagnosed_without_guessing_its_sender():
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter.send = AsyncMock()
    adapter.handle_message = AsyncMock()
    update = {"update_type": "message_created", "timestamp": 1792261800000, "user_locale": "ru"}
    assert await adapter._dispatch_update(update) == "invalid_update"
    adapter.send.assert_not_awaited()
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_envelope", [False, True])
async def test_failed_captionless_inbound_media_is_explained_without_llm(empty_envelope) -> None:
    from plugins.max.common import AccessPolicy

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter.platform = "max"
    adapter._client = SimpleNamespace(download_media=AsyncMock(side_effect=MaxApiError("download failed")))
    adapter._bot_user_id = None
    adapter._bot_username = None
    adapter._chat_target_types = {}
    adapter._target_store = None
    adapter._access = AccessPolicy(allowed_users={"42"})
    adapter._require_mention = True
    adapter._chat_dispatch_locks = {}
    adapter._chat_media_download_locks = {}
    adapter._media_download_semaphore = asyncio.Semaphore(2)
    adapter._last_group_users = {}
    adapter._handle_local_command = AsyncMock(return_value=False)
    adapter.send = AsyncMock(return_value=SimpleNamespace(success=True))
    adapter.handle_message = AsyncMock()
    update = {"update_type": "message_created", "message": {
        "sender": {"user_id": "42"}, "recipient": {"chat_type": "dialog"},
        "body": {"mid": "failed-media", "text": "", "attachments": [] if empty_envelope else [
            {"type": "video", "payload": {"url": "https://vu.okcdn.ru/video.mp4"}}]},
    }}
    assert await adapter._dispatch_update(update) == "media_failed"
    adapter.handle_message.assert_not_awaited()
    adapter.send.assert_awaited_once()
    assert ("пустое" if empty_envelope else "Не удалось") in adapter.send.await_args.args[1]
    assert "http" not in adapter.send.await_args.args[1]
    if empty_envelope:
        adapter._client.download_media.assert_not_awaited()


def test_attachment_from_payload_keeps_nested_token_without_url() -> None:
    attachment = attachment_from_payload(
        {
            "type": "video",
            "payload": {"token": "video-token", "filename": "clip.mp4"},
        }
    )

    assert attachment is not None
    assert attachment.url is None
    assert attachment.token == "video-token"
    assert attachment.filename == "clip.mp4"


def test_attachment_from_payload_uses_safe_url_basename() -> None:
    attachment = attachment_from_payload(
        {
            "type": "file",
            "url": "https://fu.oneme.ru/a/../report.pdf?token=hidden",
        }
    )

    assert attachment is not None
    assert attachment.filename == "report.pdf"
    assert attachment.mime_type == "application/octet-stream"


def test_attachment_from_payload_ignores_unsupported_types() -> None:
    assert attachment_from_payload({"type": "sticker", "payload": {}}) is None


def test_max_media_limit_is_exactly_50_million_bytes() -> None:
    assert DEFAULT_MEDIA_MAX_BYTES == 50_000_000
    assert MAX_ATTACHMENT_SIZE == 50_000_000


def test_image_dimensions_enforce_max_side_length() -> None:
    assert validate_image_dimensions(_png_bytes(7680, 1)) == (7680, 1)
    with pytest.raises(ValueError, match="7680"):
        validate_image_dimensions(_png_bytes(7681, 1))


def test_heic_dimensions_when_heif_support_is_installed() -> None:
    pytest.importorskip("pillow_heif")
    output = BytesIO()
    Image.new("RGB", (320, 240)).save(output, format="HEIF")
    assert validate_image_dimensions(output.getvalue(), filename="sample.heic") == (320, 240)


@pytest.mark.asyncio
async def test_upload_rejects_file_over_default_limit_before_api_request(tmp_path) -> None:
    class _Client(MaxClient):
        def __init__(self) -> None:
            self.requested = False

        async def _request(self, *args, **kwargs):
            self.requested = True
            raise AssertionError("oversized file must be rejected before API request")

    path = tmp_path / "oversize.bin"
    with path.open("wb") as file_obj:
        file_obj.truncate(DEFAULT_MEDIA_MAX_BYTES + 1)

    client = _Client()
    with pytest.raises(MaxApiError, match="exceeds configured size limit"):
        await client.upload_media(
            path,
            media_type="file",
            max_bytes=DEFAULT_MEDIA_MAX_BYTES,
        )
    assert client.requested is False


@pytest.mark.asyncio
async def test_exact_media_boundary_is_accepted_without_buffering_file(tmp_path) -> None:
    class Client(MaxClient):
        async def _request(self, *args, **kwargs):
            return {"url": "https://fu.oneme.ru/upload"}

        async def _upload_multipart(self, info, **kwargs):
            content = kwargs["content"]
            assert hasattr(content, "read") and not isinstance(content, bytes)
            return {"token": "bounded-token"}

    cap = 8 * 1024 * 1024
    path = tmp_path / "boundary.txt"
    with path.open("wb") as stream:
        stream.truncate(cap)
    client = Client("test-token")
    try:
        assert (await client.upload_media(path, media_type="file", max_bytes=cap))["token"] == "bounded-token"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_download_rejects_redirect_to_internal_network_without_requesting_it() -> None:
    requested = []

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://127.0.0.1/private"})

    client = MaxClient("test-token", media_http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        with pytest.raises(MaxApiError, match="redirect URL is not allowed"):
            await client.download_media("https://fd.oneme.ru/file")
        assert requested == ["https://fd.oneme.ru/file"]
    finally:
        await client.close()


@pytest.mark.parametrize("with_length", [True, False])
@pytest.mark.asyncio
async def test_download_enforces_size_even_without_content_length(with_length) -> None:
    def handler(request):
        response = httpx.Response(200, content=b"123456789")
        if not with_length:
            del response.headers["Content-Length"]
        return response

    client = MaxClient("test-token", media_http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        with pytest.raises(MaxApiError, match="exceeds configured size limit"):
            await client.download_media("https://fd.oneme.ru/file", max_bytes=8)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_upload_rejects_oversized_image_dimensions_before_api_request(tmp_path) -> None:
    class _Client(MaxClient):
        def __init__(self) -> None:
            self.requested = False

        async def _request(self, *args, **kwargs):
            self.requested = True
            raise AssertionError("invalid image must be rejected before API request")

    path = tmp_path / "wide.png"
    path.write_bytes(_png_bytes(7681, 1))
    client = _Client()

    with pytest.raises(MaxApiError, match="dimensions"):
        await client.upload_media(path, media_type="image")
    assert client.requested is False


@pytest.mark.parametrize(
    "url",
    [
        "https://iu.oneme.ru/file.png",
        "https://fu.oneme.ru/file.pdf",
        "https://vu.okcdn.ru/file.mp4",
        "https://cdn.max.ru/file.bin",
    ],
)
def test_official_media_hosts_are_allowed(url: str) -> None:
    assert is_allowed_media_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://iu.oneme.ru/file.png",
        "https://127.0.0.1/file.png",
        "https://iu.oneme.ru.evil.example/file.png",
        "https://evil.example/file.png",
        "not-a-url",
    ],
)
def test_media_url_guard_rejects_non_official_or_unsafe_hosts(url: str) -> None:
    assert is_allowed_media_url(url) is False


@pytest.mark.parametrize(
    ("path", "expected"),
    [("photo.png", "image"), ("clip.mp4", "video"), ("voice.ogg", "audio"), ("report.pdf", "file")],
)
def test_media_type_for_file(path: str, expected: str) -> None:
    assert media_type_for_file(path) == expected


def test_media_type_for_file_supports_voice_and_force_document() -> None:
    assert media_type_for_file("voice.bin", is_voice=True) == "audio"
    assert media_type_for_file("photo.png", force_document=True) == "file"


def test_mime_type_for_file_uses_extension_then_safe_fallback() -> None:
    assert mime_type_for_file("photo.png", "image") == "image/png"
    assert mime_type_for_file("unknown.max", "file") == "application/octet-stream"


@pytest.mark.asyncio
async def test_client_download_media_does_not_send_bot_token_to_cdn() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "image/png", "content-length": "8"},
            content=b"\x89PNG\r\n\x1a\n",
            request=request,
        )

    api_http = httpx.AsyncClient(
        base_url="https://platform-api2.max.ru",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}, request=request)),
    )
    media_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MaxClient(
        "secret-token",
        http_client=api_http,
        media_http_client=media_http,
    )

    data, mime_type = await client.download_media("https://iu.oneme.ru/file.png", max_bytes=16)
    await client.close()

    assert data.startswith(b"\x89PNG")
    assert mime_type == "image/png"
    assert seen
    assert "authorization" not in seen[0].headers


@pytest.mark.asyncio
async def test_client_upload_media_uses_current_upload_contract(tmp_path) -> None:
    uploaded = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/uploads"
        assert request.url.params["type"] == "file"
        return httpx.Response(
            200,
            json={"url": "https://fu.oneme.ru/upload.do?sig=opaque"},
            request=request,
        )

    def media_handler(request: httpx.Request) -> httpx.Response:
        uploaded.append(request)
        return httpx.Response(200, json={"token": "uploaded-token"}, request=request)

    path = tmp_path / "report.txt"
    path.write_text("hello", encoding="utf-8")
    api_http = httpx.AsyncClient(
        base_url="https://platform-api2.max.ru",
        transport=httpx.MockTransport(api_handler),
    )
    media_http = httpx.AsyncClient(transport=httpx.MockTransport(media_handler))
    client = MaxClient(
        "secret-token",
        http_client=api_http,
        media_http_client=media_http,
    )

    result = await client.upload_media(path, media_type="file", max_bytes=16)
    await client.close()

    assert result["token"] == "uploaded-token"
    assert uploaded
    assert b"report.txt" in uploaded[0].content
    assert b"hello" in uploaded[0].content
    assert "authorization" not in uploaded[0].headers


@pytest.mark.asyncio
async def test_adapter_caches_incoming_media_into_hermes_event(monkeypatch, tmp_path) -> None:
    class _Client:
        async def download_media_to_file(self, url: str, path: Path, *, max_bytes: int):
            assert url == "https://iu.oneme.ru/photo.png"
            assert max_bytes == 1024
            data = _png_bytes()
            path.write_bytes(data)
            return len(data), "image/png"

    cached = type(
        "Cached",
        (),
        {
            "path": "/home/user/.hermes/cache/images/max.png",
            "media_type": "image/png",
            "context_note": lambda self: "[image 'photo.png' saved at: /home/user/.hermes/cache/images/max.png]",
        },
    )()
    cache_threads = []

    def cache_media(*args, **kwargs):
        cache_threads.append(threading.get_ident())
        return cached, None

    monkeypatch.setattr(max_adapter_module, "_cache_media_file", cache_media)
    monkeypatch.setattr(max_adapter_module, "_max_home", lambda: tmp_path)

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._media_max_bytes = 1024
    adapter._upload_max_bytes = 1024
    adapter.platform = "max"
    message = MaxMessage(
        message_id="mid-1",
        user_id="user-1",
        user_name="User",
        chat_id="user-1",
        chat_type="dialog",
        chat_title=None,
        text="Посмотри",
        attachments=(
            {
                "type": "image",
                "payload": {"url": "https://iu.oneme.ru/photo.png", "filename": "photo.png"},
            },
        ),
    )
    event = _build_message_event(adapter, message)

    await adapter._populate_message_media(message, event)

    assert event.media_urls == ["/home/user/.hermes/cache/images/max.png"]
    assert event.media_types == ["image/png"]
    assert "saved at" in event.text
    assert cache_threads and cache_threads[0] != threading.get_ident()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['validation', 'cache'])
async def test_cancellation_waits_for_file_worker_and_removes_temporary_files(monkeypatch, tmp_path, phase):
    entered, release = threading.Event(), threading.Event()
    final_path = tmp_path / 'synthetic-cached-file'

    class Client:
        async def download_media_to_file(self, _url, path, *, max_bytes):
            path.write_bytes(_png_bytes())
            return path.stat().st_size, 'image/png'

    def validate(_path, **_kwargs):
        if phase == 'validation':
            entered.set()
            assert release.wait(timeout=5)
        return (1, 1)

    def cache(_path, **_kwargs):
        if phase == 'cache':
            entered.set()
            assert release.wait(timeout=5)
        final_path.write_bytes(b'synthetic')
        return SimpleNamespace(path=str(final_path), media_type='image/png'), final_path

    monkeypatch.setattr(max_adapter_module, '_max_home', lambda: tmp_path)
    monkeypatch.setattr(max_adapter_module, 'validate_image_dimensions', validate)
    monkeypatch.setattr(max_adapter_module, '_cache_media_file', cache)
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = Client()
    adapter._media_max_bytes = 1024
    adapter.platform = 'max'
    message = MaxMessage(message_id='synthetic', user_id='user', user_name=None,
        chat_id='user', chat_type='dialog', chat_title=None, text='', attachments=(
            {'type': 'image', 'payload': {'url': 'https://iu.oneme.ru/photo.png', 'filename': 'photo.png'}},))
    task = asyncio.create_task(adapter._populate_message_media(message, _build_message_event(adapter, message)))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), 'cleanup must wait until the blocking file operation has finished'
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), 'repeated cancellation must not abandon the file operation'
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not final_path.exists()
    assert not list((tmp_path / 'cache' / 'max-incoming').glob('*.part'))


@pytest.mark.asyncio
async def test_inbound_media_failure_log_does_not_expose_exception_details(monkeypatch, tmp_path, caplog):
    class Client:
        async def download_media_to_file(self, _url, _path, *, max_bytes):
            raise MaxApiError('synthetic-sensitive-url-and-token')
    monkeypatch.setattr(max_adapter_module, '_max_home', lambda: tmp_path)
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = Client()
    adapter._media_max_bytes = 1024
    adapter.platform = 'max'
    message = MaxMessage(message_id='synthetic', user_id='user', user_name=None,
        chat_id='user', chat_type='dialog', chat_title=None, text='', attachments=(
            {'type': 'file', 'payload': {'url': 'https://iu.oneme.ru/file.txt', 'filename': 'file.txt'}},))
    event = _build_message_event(adapter, message)
    await adapter._populate_message_media(message, event)
    assert 'synthetic-sensitive-url-and-token' not in caplog.text
    assert event.metadata['max_media_errors'][0]['category'] == 'download_or_format'


@pytest.mark.asyncio
async def test_adapter_rejects_inbound_image_over_dimension_limit(monkeypatch, tmp_path) -> None:
    class _Client:
        async def download_media_to_file(self, url: str, path: Path, *, max_bytes: int):
            data = _png_bytes(7681, 1)
            path.write_bytes(data)
            return len(data), "image/png"

    cached = False

    def cache_media(*args, **kwargs):
        nonlocal cached
        cached = True
        raise AssertionError("oversized image must not enter Hermes cache")

    monkeypatch.setattr(max_adapter_module, "_cache_media_file", cache_media)
    monkeypatch.setattr(max_adapter_module, "_max_home", lambda: tmp_path)
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._media_max_bytes = 1024
    adapter.platform = "max"
    message = MaxMessage(
        message_id="mid-wide-image",
        user_id="user-1",
        user_name="User",
        chat_id="user-1",
        chat_type="dialog",
        chat_title=None,
        text="Посмотри",
        attachments=(
            {
                "type": "image",
                "payload": {"url": "https://iu.oneme.ru/wide.png", "filename": "wide.png"},
            },
        ),
    )
    event = _build_message_event(adapter, message)

    await adapter._populate_message_media(message, event)

    assert cached is False
    assert event.media_urls == []
    assert "не удалось скачать" in event.text


@pytest.mark.asyncio
async def test_unsupported_audio_is_sent_unchanged_as_document(tmp_path) -> None:
    class _Client:
        def __init__(self) -> None:
            self.upload_types = []
            self.messages = []

        async def upload_media(self, path, *, media_type, **kwargs):
            self.upload_types.append(media_type)
            if media_type == "audio":
                raise MaxApiError(
                    "Audio upload rejected",
                    code="file_extension_forbidden",
                    status_code=400,
                )
            return {"token": "document-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.messages.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "document-mid"}}}

    audio_path = tmp_path / "original.wav"
    audio_path.write_bytes(b"original audio bytes")
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._media_max_bytes = 1024
    adapter._chat_target_types = {"user-1": "user"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    adapter.validate_media_delivery_path = lambda path: str(path)

    result = await adapter.send_voice("user-1", str(audio_path), caption="Речь")

    assert result.success is True
    assert adapter._client.upload_types == ["audio", "file"]
    sent = adapter._client.messages[0]
    assert sent[2]["attachments"] == [{"type": "file", "payload": {"token": "document-token"}}]
    assert sent[1] == "Речь\n\nАудиоформат не поддержан MAX; исходный файл отправлен как документ."


@pytest.mark.asyncio
async def test_audio_send_rejection_falls_back_to_document_without_losing_caption(tmp_path) -> None:
    class _Client:
        def __init__(self) -> None:
            self.upload_types = []
            self.attempts = []

        async def upload_media(self, path, *, media_type, **kwargs):
            del path, kwargs
            self.upload_types.append(media_type)
            return {"token": f"{media_type}-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.attempts.append((target_id, text, kwargs))
            attachments = kwargs.get("attachments", [])
            if attachments and attachments[0]["type"] == "audio":
                raise MaxApiError(
                    "Audio format rejected",
                    code="unsupported_audio_format",
                    status_code=415,
                )
            return {"message": {"body": {"mid": f"mid-{len(self.attempts)}"}}}

    audio_path = tmp_path / "recording.wav"
    audio_path.write_bytes(b"original audio bytes")
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._media_max_bytes = 1024
    adapter._chat_target_types = {"user-1": "user"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    adapter.validate_media_delivery_path = lambda path: str(path)
    caption = "Проверка " + ("длинной подписи " * 300)

    result = await adapter.send_voice("user-1", str(audio_path), caption=caption)

    assert result.success is True
    assert adapter._client.upload_types == ["audio", "file"]
    accepted = [
        call for call in adapter._client.attempts
        if not call[2].get("attachments")
        or call[2]["attachments"][0]["type"] == "file"
    ]
    assert accepted[0][2]["attachments"] == [
        {"type": "file", "payload": {"token": "file-token"}}
    ]
    assert "Проверка" in "".join(call[1] for call in accepted)
    assert "Аудиоформат не поддержан MAX" in "".join(call[1] for call in accepted)
    assert "Аудиоформат не поддержан MAX" not in adapter._client.attempts[1][1]


@pytest.mark.parametrize("reject_at", ["upload", "send"])
@pytest.mark.asyncio
async def test_standalone_audio_falls_back_to_document(monkeypatch, tmp_path, reject_at) -> None:
    class _Client:
        instances = []

        def __init__(self, *args, **kwargs):
            del args, kwargs
            self.upload_types = []
            self.attempts = []
            self.__class__.instances.append(self)

        async def upload_media(self, path, *, media_type, **kwargs):
            del path, kwargs
            self.upload_types.append(media_type)
            if reject_at == "upload" and media_type == "audio":
                raise MaxApiError(
                    "Audio format rejected",
                    code="file_extension_forbidden",
                    status_code=400,
                )
            return {"token": f"{media_type}-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.attempts.append((target_id, text, kwargs))
            attachments = kwargs.get("attachments", [])
            if reject_at == "send" and attachments and attachments[0]["type"] == "audio":
                raise MaxApiError(
                    "Audio format rejected",
                    code="unsupported_audio_format",
                    status_code=415,
                )
            return {"message": {"body": {"mid": f"cron-{len(self.attempts)}"}}}

        async def close(self):
            return None

    monkeypatch.setattr(max_adapter_module, "MaxClient", _Client)
    config = SimpleNamespace(
        token="test-token",
        extra={"target_path": str(tmp_path / "targets.sqlite3"), "media_max_bytes": 1024},
    )
    audio_path = tmp_path / "voice.ogg"
    audio_path.write_bytes(b"original audio bytes")

    result = await standalone_send(
        config,
        "user-1",
        "Голосовое сообщение",
        media_files=[(str(audio_path), True)],
    )

    assert result["success"] is True
    client = _Client.instances[0]
    assert client.upload_types == ["audio", "file"]
    document_send = next(
        call for call in client.attempts
        if call[2].get("attachments", [{}])[0].get("type") == "file"
    )
    assert document_send[2]["attachments"] == [
        {"type": "file", "payload": {"token": "file-token"}}
    ]
    assert any(
        "Аудиоформат не поддержан MAX" in call[1]
        for call in client.attempts
    )


@pytest.mark.asyncio
async def test_adapter_resolves_inbound_video_token_before_download(monkeypatch, tmp_path) -> None:
    class _Client:
        async def get_video(self, token: str):
            assert token == "video-token"
            return {"urls": {"mp4": "https://vu.okcdn.ru/video.mp4"}}

        async def download_media_to_file(self, url: str, path: Path, *, max_bytes: int):
            assert url == "https://vu.okcdn.ru/video.mp4"
            path.write_bytes(b"video-bytes")
            return len(b"video-bytes"), "video/mp4"

    cached = type(
        "Cached",
        (),
        {
            "path": "/home/user/.hermes/cache/videos/max.mp4",
            "media_type": "video/mp4",
            "context_note": lambda self: "[video saved at: /home/user/.hermes/cache/videos/max.mp4]",
        },
    )()
    monkeypatch.setattr(max_adapter_module, "_cache_media_file", lambda *args, **kwargs: (cached, None))
    monkeypatch.setattr(max_adapter_module, "_max_home", lambda: tmp_path)

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter.platform = "max"
    adapter._media_max_bytes = 1024
    message = MaxMessage(
        message_id="mid-video",
        user_id="user-1",
        user_name="User",
        chat_id="user-1",
        chat_type="dialog",
        chat_title=None,
        text="Видео",
        attachments=({"type": "video", "payload": {"token": "video-token"}},),
    )
    event = _build_message_event(adapter, message)

    await adapter._populate_message_media(message, event)

    assert event.media_urls == ["/home/user/.hermes/cache/videos/max.mp4"]
    assert event.media_types == ["video/mp4"]


@pytest.mark.asyncio
async def test_adapter_sends_media_tag_as_token_attachment(monkeypatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.uploads = []
            self.sent = []

        async def upload_media(self, path, *, media_type, max_bytes, mime_type):
            self.uploads.append((path, media_type, max_bytes, mime_type))
            return {"token": "file-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "media-mid"}}}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._media_max_bytes = 1024
    adapter._upload_max_bytes = 1024
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    monkeypatch.setattr(
        adapter,
        "extract_media",
        lambda _content: ([("/tmp/report.pdf", False)], "Отчёт"),
        raising=False,
    )
    monkeypatch.setattr(
        adapter,
        "filter_media_delivery_paths",
        lambda media_files: media_files,
        raising=False,
    )

    result = await adapter.send("user-1", "MEDIA:/tmp/report.pdf\nОтчёт")

    assert result.success is True
    assert adapter._client.uploads == [
        ("/tmp/report.pdf", "file", 1024, "application/pdf")
    ]
    assert adapter._client.sent[0][1] == "Отчёт"
    assert adapter._client.sent[0][2]["attachments"] == [
        {"type": "file", "payload": {"token": "file-token"}}
    ]


@pytest.mark.asyncio
async def test_group_session_id_is_translated_back_to_real_max_chat() -> None:
    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "group-mid"}}}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"group-1": "chat"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    result = await adapter.send("group-1::user::member-1", "hello")

    assert result.success is True
    assert adapter._client.sent[0][0] == "group-1"
    assert adapter._client.sent[0][2]["target_type"] == "chat"


@pytest.mark.asyncio
async def test_typing_actions_use_documented_group_action_and_skip_unmapped_dm() -> None:
    class _Client:
        def __init__(self) -> None:
            self.actions = []

        async def send_action(self, chat_id, action):
            self.actions.append((chat_id, action))
            return {"success": True}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    adapter._chat_target_types = {"group-1": "chat", "user-1": "user"}

    await adapter.send_typing("group-1::user::member-1", {"max_target_type": "chat"})
    await adapter.stop_typing("group-1::user::member-1")
    await adapter.send_typing("user-1")

    assert adapter._client.actions == [("group-1", "typing_on")]


def test_max_text_chunks_preserve_every_character() -> None:
    text = ("A" * 3999) + " \n" + ("Б" * 4001) + "  "

    chunks = max_adapter_module._split_preserving_content(text, 4000)

    assert "".join(chunks) == text
    assert all(len(chunk) <= 4000 for chunk in chunks)


@pytest.mark.asyncio
async def test_long_text_failure_preserves_confirmed_partial_delivery(monkeypatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append(text)
            if len(self.sent) == 3:
                raise MaxApiError("MAX API 400: rejected", status_code=400)
            return {"message": {"body": {"mid": f"mid-{len(self.sent)}"}}}

    async def single_attempt(operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(max_adapter_module, "with_backoff", single_attempt)
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    content = "x" * (max_adapter_module.MAX_MESSAGE_LENGTH * 2 + 1)

    result = await adapter.send("user-1", content)

    assert result.success is False
    assert result.message_id == "mid-2"
    assert result.continuation_message_ids == ("mid-1",)
    assert result.raw_response["partial_overflow"] is True
    assert result.raw_response["delivered_prefix"] == content[:8000]
    assert adapter._send_retry_is_final(result) is False


@pytest.mark.asyncio
async def test_ambiguous_long_text_failure_is_final_and_not_resubmitted(monkeypatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append(text)
            if len(self.sent) == 2:
                raise MaxApiError(
                    "MAX transport error: ReadTimeout",
                    code="transport_error",
                    outcome_uncertain=True,
                )
            return {"message": {"body": {"mid": "mid-1"}}}

    async def single_attempt(operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(max_adapter_module, "with_backoff", single_attempt)
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    result = await adapter.send("user-1", "x" * (max_adapter_module.MAX_MESSAGE_LENGTH + 1))

    assert result.success is False
    assert result.raw_response["delivery_uncertain"] is True
    assert "partial_overflow" not in result.raw_response
    assert adapter._send_retry_is_final(result) is True
    assert len(adapter._client.sent) == 2


@pytest.mark.asyncio
async def test_media_batch_delivers_successful_files_and_reports_partial_failure(monkeypatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def upload_media(self, path, *, media_type, max_bytes, mime_type):
            if str(path).endswith("bad.pdf"):
                raise max_adapter_module.MaxApiError("bad attachment")
            return {"token": "good-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "partial-mid"}}}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._media_max_bytes = 1024
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    monkeypatch.setattr(
        adapter,
        "extract_media",
        lambda _content: ([
            ("/tmp/bad.pdf", False),
            ("/tmp/good.pdf", False),
        ], "files"),
        raising=False,
    )
    monkeypatch.setattr(adapter, "filter_media_delivery_paths", lambda media_files: media_files, raising=False)

    result = await adapter.send("user-1", "MEDIA:/tmp/bad.pdf MEDIA:/tmp/good.pdf")

    assert result.success is False
    assert result.error_kind == "partial_media"
    assert adapter._client.sent[0][2]["attachments"] == [
        {"type": "file", "payload": {"token": "good-token"}}
    ]


@pytest.mark.asyncio
async def test_media_batch_splits_file_from_image_video(monkeypatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def upload_media(self, path, *, media_type, max_bytes, mime_type):
            del path, max_bytes, mime_type
            return {"token": f"{media_type}-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            mid = f"mid-{len(self.sent)}"
            return {"message": {"body": {"mid": mid}}}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._media_max_bytes = 1024
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    result = await adapter._send_media_files(
        "user-1",
        "mixed media",
        [
            ("photo.png", False),
            ("clip.mp4", False),
            ("report.pdf", False),
        ],
    )

    assert result.success is True
    assert len(adapter._client.sent) == 2
    assert [item["type"] for item in adapter._client.sent[0][2]["attachments"]] == [
        "image",
        "video",
    ]
    assert adapter._client.sent[1][1] == ""
    assert adapter._client.sent[1][2]["attachments"] == [
        {"type": "file", "payload": {"token": "file-token"}}
    ]


@pytest.mark.asyncio
async def test_standalone_sender_delivers_media_files(monkeypatch, tmp_path) -> None:
    class _Client:
        sent = []

        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def upload_media(self, path, *, media_type, max_bytes, mime_type):
            assert media_type == "file"
            assert max_bytes == 1024
            assert mime_type == "application/pdf"
            return {"token": "cron-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "cron-mid"}}}

        async def close(self):
            return None

    monkeypatch.setattr(max_adapter_module, "MaxClient", _Client)
    config = SimpleNamespace(
        token="secret-token",
        extra={"target_path": str(tmp_path / "targets.sqlite3"), "upload_max_bytes": 1024},
    )
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-test")

    result = await standalone_send(
        config,
        "user-1",
        "Отчёт",
        media_files=[str(report)],
    )

    assert result["success"] is True
    assert _Client.sent[0][2]["attachments"] == [
        {"type": "file", "payload": {"token": "cron-token"}}
    ]


@pytest.mark.asyncio
async def test_standalone_sender_delivers_text_without_media(monkeypatch, tmp_path) -> None:
    class _Client:
        sent = []

        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "cron-text-mid"}}}

        async def close(self):
            return None

    monkeypatch.setattr(max_adapter_module, "MaxClient", _Client)
    config = SimpleNamespace(token="secret-token", extra={"target_path": str(tmp_path / "targets.sqlite3")})

    result = await standalone_send(config, "user-1", "Плановое уведомление")

    assert result["success"] is True
    assert _Client.sent == [("user-1", "Плановое уведомление", {"target_type": "user"})]


@pytest.mark.asyncio
async def test_send_multiple_images_returns_aggregate_send_result() -> None:
    from plugins.max.adapter import SendResult

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    calls = []

    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def send_message(self, chat_id, text, **kwargs):
            self.sent.append((chat_id, text, kwargs))
            return {"message": {"body": {"mid": "notice-mid"}}}

    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    async def send_image(chat_id, image_url, **kwargs):
        calls.append(image_url)
        if image_url.endswith("failed.png"):
            return SendResult(success=False, error="upload failed")
        return SendResult(success=True, message_id=f"mid-{len(calls)}")

    adapter.send_image = send_image

    result = await adapter.send_multiple_images(
        "user-1",
        [
            ("https://img.example/one.png", "one"),
            ("https://img.example/failed.png", "bad"),
            ("https://img.example/two.png", "two"),
        ],
    )

    assert result.success is True
    assert result.message_id == "mid-3"
    assert result.continuation_message_ids == ("mid-1",)
    assert result.raw_response["failed_images"][0]["index"] == 2
    assert adapter._client.sent[0][1] == "Не удалось доставить изображения №2. Остальные изображения отправлены."


@pytest.mark.asyncio
async def test_send_multiple_images_continues_after_unexpected_error() -> None:
    from plugins.max.adapter import SendResult

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    calls = 0

    async def send_image(chat_id, image_url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic error")
        return SendResult(success=True, message_id="delivered")

    adapter.send_image = send_image
    result = await adapter.send_multiple_images(
        "user-1", [("https://img.example/fail.png", ""), ("https://img.example/ok.png", "")]
    )

    assert result.success is True
    assert result.message_id == "delivered"
    assert result.error_kind == "partial_media"
    assert "synthetic error" in result.error


@pytest.mark.asyncio
async def test_send_multiple_images_notifies_user_when_every_image_fails() -> None:
    from plugins.max.adapter import SendResult

    class _Client:
        def __init__(self) -> None:
            self.sent = []

        async def send_message(self, chat_id, text, **kwargs):
            self.sent.append((chat_id, text, kwargs))
            return {"message": {"body": {"mid": "notice-mid"}}}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    async def fail_send_image(*args, **kwargs):
        return SendResult(success=False, error="upload failed")

    adapter.send_image = fail_send_image
    result = await adapter.send_multiple_images(
        "user-1", [("https://img.example/a.png", ""), ("https://img.example/b.png", "")]
    )

    assert result.success is False
    assert adapter._client.sent[0][1] == "Не удалось доставить изображения №1, №2."


@pytest.mark.asyncio
async def test_send_multiple_images_does_not_count_success_without_remote_id() -> None:
    from plugins.max.adapter import SendResult

    adapter = object.__new__(max_adapter_module.MaxAdapter)

    async def unconfirmed_send(*_args, **_kwargs):
        return SendResult(success=True)

    adapter.send_image = unconfirmed_send
    result = await adapter.send_multiple_images(
        "user-1", [("https://img.example/unconfirmed.png", "")]
    )

    assert result.success is False
    assert "did not confirm" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("caption_length", [4001, 4500, 12000])
async def test_local_media_caption_is_split_without_truncation(tmp_path, caption_length) -> None:
    media_path = tmp_path / "image.png"
    media_path.write_bytes(b"image")

    class _Client:
        def __init__(self):
            self.sent = []

        async def upload_media(self, path, **kwargs):
            return {"token": "image-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append(text)
            return {"message": {"body": {"mid": f"mid-{len(self.sent)}"}}}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._chat_target_types = {"user-1": "user"}
    adapter._media_max_bytes = 1024
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    adapter.validate_media_delivery_path = lambda path: str(path)
    caption = "я" * caption_length

    result = await adapter.send_image_file("user-1", str(media_path), caption=caption)

    assert result.success is True
    expected = [caption[i:i + 4000] for i in range(0, caption_length, 4000)]
    assert adapter._client.sent == expected
    assert result.message_id == f"mid-{len(expected)}"
    assert result.continuation_message_ids == tuple(f"mid-{i}" for i in range(1, len(expected)))


@pytest.mark.asyncio
async def test_adapter_direct_hermes_media_hooks_use_native_attachments(monkeypatch, tmp_path) -> None:
    class _Client:
        def __init__(self) -> None:
            self.uploads = []
            self.sent = []

        async def upload_media(self, path, *, media_type, max_bytes, mime_type, **kwargs):
            self.uploads.append((str(path), media_type, max_bytes, mime_type))
            return {"token": f"{media_type}-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": f"mid-{len(self.sent)}"}}}

    files = {
        "image": tmp_path / "картина.png",
        "file": tmp_path / "отчет.pdf",
        "audio": tmp_path / "голос.ogg",
        "video": tmp_path / "ролик.mp4",
    }
    for path in files.values():
        path.write_bytes(b"media")
    client = _Client()
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = client
    adapter._chat_target_types = {"user-1": "user"}
    adapter._media_max_bytes = 1024
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()
    monkeypatch.setattr(adapter, "validate_media_delivery_path", lambda path: path)

    assert (await adapter.send_image_file("user-1", str(files["image"]))).success is True
    assert (await adapter.send_document("user-1", str(files["file"]), file_name="отчет.pdf")).success is True
    assert (await adapter.send_voice("user-1", str(files["audio"]))).success is True
    assert (await adapter.send_video("user-1", str(files["video"]))).success is True

    assert [item[1] for item in client.uploads] == ["image", "file", "audio", "video"]
    assert all(item[2]["attachments"][0]["payload"]["token"].endswith("-token") for item in client.sent)


@pytest.mark.asyncio
async def test_adapter_edit_message_keeps_chat_id_for_rate_limiter() -> None:
    class _Client:
        async def edit_message(self, message_id, text):
            assert message_id == "mid-1"
            assert text == "updated"
            return {"success": True}

    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = _Client()
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    result = await adapter.edit_message("user-1", "mid-1", "updated")

    assert result.success is True
    assert result.message_id == "mid-1"


@pytest.mark.asyncio
async def test_adapter_remote_image_is_reuploaded_through_max_upload_flow(monkeypatch, tmp_path) -> None:
    class _Client:
        def __init__(self) -> None:
            self.uploads = []
            self.sent = []

        async def download_media_to_file(self, url, path, *, max_bytes, allowed_hosts):
            assert url == "https://fal.media/result.png"
            assert max_bytes == 1024
            assert "fal.media" in allowed_hosts
            path.write_bytes(b"png-bytes")
            return len(b"png-bytes"), "image/png"

        async def upload_media(self, path, *, filename, media_type, max_bytes, mime_type):
            self.uploads.append((path.read_bytes(), filename, media_type, max_bytes, mime_type))
            return {"token": "remote-image-token"}

        async def send_message(self, target_id, text, **kwargs):
            self.sent.append((target_id, text, kwargs))
            return {"message": {"body": {"mid": "remote-mid"}}}

    client = _Client()
    monkeypatch.setattr(max_adapter_module, "_max_home", lambda: tmp_path)
    adapter = object.__new__(max_adapter_module.MaxAdapter)
    adapter._client = client
    adapter._chat_target_types = {"user-1": "user"}
    adapter._media_max_bytes = 1024
    adapter._rate_limiter = max_adapter_module.MaxRateLimiter()

    result = await adapter.send_image("user-1", "https://fal.media/result.png", caption="Готово")

    assert result.success is True
    assert client.uploads == [(b"png-bytes", "result.png", "image", 50_000_000, "image/png")]
    assert client.sent[0][2]["attachments"] == [
        {"type": "image", "payload": {"token": "remote-image-token"}}
    ]
