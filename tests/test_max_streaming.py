"""Streaming contracts use synthetic payloads and never contact MAX."""
from __future__ import annotations

import asyncio
import errno
import hashlib
from pathlib import Path
import tracemalloc
import threading

import httpx
import pytest

from plugins.max.client import DEFAULT_MEDIA_MAX_BYTES, MaxApiError, MaxClient


class Chunks(httpx.AsyncByteStream):
    def __init__(self, count, size=65536, *, pause=None):
        self.count, self.size, self.pause = count, size, pause
    async def __aiter__(self):
        for index in range(self.count):
            if self.pause and index == 1:
                self.pause.set()
                await asyncio.sleep(60)
            yield b'x' * self.size


class SizedChunks(httpx.AsyncByteStream):
    def __init__(self, size):
        self.size = size

    async def __aiter__(self):
        remaining = self.size
        chunk = b'x' * 65536
        while remaining:
            part = chunk[:min(remaining, len(chunk))]
            remaining -= len(part)
            yield part


def client_with_stream(stream, *, status=200, headers=None):
    client = MaxClient('synthetic-token')
    client._media_http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, headers=headers, stream=stream, request=request)))
    return client


@pytest.mark.asyncio
async def test_stream_download_preserves_bytes_without_byte_api(tmp_path):
    client = client_with_stream(Chunks(160))
    path = tmp_path / 'payload.part'
    try:
        size, mime = await client.download_media_to_file('https://cdn.max.ru/test', path, max_bytes=11_000_000)
        assert size == 160 * 65536
        assert mime == ''
        assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(b'x' * size).digest()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stream_download_removes_partial_on_limit(tmp_path):
    client = client_with_stream(Chunks(3, 10))
    path = tmp_path / 'payload.part'
    try:
        with pytest.raises(MaxApiError):
            await client.download_media_to_file('https://cdn.max.ru/test', path, max_bytes=20)
        assert not path.exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stream_download_cancellation_removes_partial(tmp_path):
    ready = asyncio.Event()
    client = client_with_stream(Chunks(3, 10, pause=ready))
    path = tmp_path / 'payload.part'
    try:
        task = asyncio.create_task(client.download_media_to_file('https://cdn.max.ru/test', path, max_bytes=100))
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stream_download_cannot_overwrite_existing_file(tmp_path):
    client = client_with_stream(Chunks(1, 10))
    path = tmp_path / 'existing.part'
    path.write_bytes(b'original')
    try:
        with pytest.raises(FileExistsError):
            await client.download_media_to_file('https://cdn.max.ru/test', path, max_bytes=DEFAULT_MEDIA_MAX_BYTES)
        assert path.read_bytes() == b'original'
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_two_maximum_downloads_are_bounded_in_python_memory(tmp_path):
    clients = [client_with_stream(SizedChunks(DEFAULT_MEDIA_MAX_BYTES)) for _ in range(2)]
    paths = [tmp_path / f'{index}.part' for index in range(2)]
    tracemalloc.start()
    try:
        results = await asyncio.gather(*(client.download_media_to_file('https://cdn.max.ru/test', path)
                                         for client, path in zip(clients, paths)))
        _, peak = tracemalloc.get_traced_memory()
        assert [size for size, _ in results] == [DEFAULT_MEDIA_MAX_BYTES] * 2
        assert [path.stat().st_size for path in paths] == [DEFAULT_MEDIA_MAX_BYTES] * 2
        assert peak < 15_000_000
    finally:
        tracemalloc.stop()
        await asyncio.gather(*(client.close() for client in clients))


@pytest.mark.asyncio
async def test_advertised_size_one_byte_over_limit_is_rejected_before_body(tmp_path):
    from plugins.max.client import MAX_INBOUND_MEDIA_HARD_CAP
    client = client_with_stream(Chunks(1), headers={'Content-Length': str(MAX_INBOUND_MEDIA_HARD_CAP + 1)})
    path = tmp_path / 'too-large.part'
    try:
        with pytest.raises(MaxApiError):
            await client.download_media_to_file('https://cdn.max.ru/test', path)
        assert not path.exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stream_redirect_to_local_network_is_rejected_and_sends_no_token(tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(302, headers={'Location': 'https://127.0.0.1/internal'}, request=request)

    client = MaxClient('synthetic-token')
    client._media_http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    path = tmp_path / 'redirect.part'
    try:
        with pytest.raises(MaxApiError):
            await client.download_media_to_file('https://cdn.max.ru/test', path)
        assert len(requests) == 1 and 'authorization' not in requests[0].headers
        assert not path.exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_disk_full_removes_partial_file(tmp_path, monkeypatch):
    import plugins.max.client as client_module

    client = client_with_stream(Chunks(1, 10))
    path = tmp_path / 'disk-full.part'
    original_fdopen = client_module.os.fdopen

    class FullDisk:
        def __init__(self, fd, mode):
            self.file = original_fdopen(fd, mode)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.file.close()

        def write(self, _chunk):
            raise OSError(errno.ENOSPC, 'synthetic full disk')

    monkeypatch.setattr(client_module.os, 'fdopen', FullDisk)
    try:
        with pytest.raises(OSError) as exc:
            await client.download_media_to_file('https://cdn.max.ru/test', path)
        assert exc.value.errno == errno.ENOSPC
        assert not path.exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stream_timeout_removes_partial_file(tmp_path):
    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'partial'
            raise httpx.ReadTimeout('synthetic timeout')

    client = client_with_stream(Interrupted())
    path = tmp_path / 'interrupted.part'
    try:
        with pytest.raises(MaxApiError) as exc:
            await client.download_media_to_file('https://cdn.max.ru/test', path)
        assert exc.value.retryable
        assert not path.exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_write_before_cleanup(tmp_path, monkeypatch):
    import plugins.max.client as client_module

    client = client_with_stream(Chunks(1, 10))
    path = tmp_path / 'slow-write.part'
    entered, release = threading.Event(), threading.Event()
    original_fdopen = client_module.os.fdopen

    class SlowFile:
        def __init__(self, fd, mode):
            self.file = original_fdopen(fd, mode)
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            self.file.close()
        def write(self, chunk):
            entered.set()
            assert release.wait(timeout=5)
            return self.file.write(chunk)

    monkeypatch.setattr(client_module.os, 'fdopen', SlowFile)
    task = asyncio.create_task(client.download_media_to_file('https://cdn.max.ru/test', path))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
    finally:
        release.set()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists()
    finally:
        await client.close()
