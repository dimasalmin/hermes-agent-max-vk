"""Synthetic coverage for large media transport; no bot credentials or real network."""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import tracemalloc
import types
import unittest
from pathlib import Path
from unittest import mock

import httpx
import pytest
from plugins.max import adapter, client, file_cache, rate_limit


class MaxLargeMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rl, cls.cl, cls.ad = rate_limit, client, adapter

    def test_progressive_attachment_not_ready_delays_and_accurate_log(self):
        sleeps: list[float] = []

        async def fake_sleep(s: float) -> None:
            sleeps.append(s)

        attempts = {"n": 0}

        async def flaky():
            attempts["n"] += 1
            if attempts["n"] <= 4:
                raise self.cl.MaxApiError(
                    "MAX API 400: attachment.not.ready",
                    status_code=400,
                    code="attachment.not.ready",
                )
            return {"ok": True}

        with self.assertLogs(self.rl.logger, level=logging.WARNING) as cm, \
             mock.patch.object(self.rl.asyncio, "sleep", side_effect=fake_sleep), \
             mock.patch.object(self.rl.random, "uniform", return_value=0.0):
            res = asyncio.run(
                self.rl.with_backoff(
                    flaky,
                    is_rate_limit=self.ad._is_media_send_retryable,
                    extract_retry_after=self.ad._media_retry_after,
                    max_attempts=self.rl.ATTACHMENT_NOT_READY_MAX_ATTEMPTS,
                )
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(sleeps, [2.0, 3.0, 5.0, 8.0])
        self.assertTrue(all("attachment not ready" in line for line in cm.output))
        self.assertFalse(any("rate limit" in line for line in cm.output))
        self.assertIsNone(
            self.ad._media_retry_after(self.cl.MaxApiError("not ready", code="attachment.not.ready"))
        )
        self.assertEqual(
            self.ad._media_retry_after(
                self.cl.MaxApiError("not ready", code="attachment.not.ready", retry_after=7.5)
            ),
            7.5,
        )
        self.assertGreaterEqual(sum(self.rl.ATTACHMENT_NOT_READY_DELAYS), 120.0)
        self.assertEqual(self.rl.ATTACHMENT_NOT_READY_MAX_ATTEMPTS, 12)

    def test_content_disposition_unicode_empty_traversal_and_header_injection(self):
        hdr = self.cl._content_disposition("Отчёт 2026.pdf")
        self.assertRegex(hdr, r'^attachment; filename="[^"\r\n;]+"; filename\*=UTF-8\'\'[A-Za-z0-9%._~-]+$')
        hdr.encode("ascii")

        # CRLF, quote, and semicolon injection must never break out of filename="..."
        inj = self.cl._content_disposition('bad"; evil=1\r\nX-Evil: 1.mp3')
        self.assertNotIn("\r", inj)
        self.assertNotIn("\n", inj)
        parts = [p.strip() for p in inj.split(";")]
        self.assertEqual(len(parts), 3, inj)
        self.assertEqual(parts[0], "attachment")
        self.assertTrue(parts[1].startswith('filename="') and parts[1].endswith('"'), parts[1])
        self.assertNotIn(";", parts[1])
        self.assertTrue(parts[2].startswith("filename*=UTF-8''"), parts[2])
        inj.encode("ascii")

        # Empty, None, whitespace, and path traversal inputs
        for edge in ("", "   ", None, "../../etc/passwd", "..", "."):
            val = self.cl._content_disposition(edge)
            val.encode("ascii")
            self.assertNotIn("..", val)
            self.assertNotIn("/", val)
            self.assertRegex(val, r'^attachment; filename="[^"\r\n;]+"; filename\*=UTF-8\'\'[^;\r\n]+$')

    def test_resumable_upload_chunks_final_token_and_chunk_retry(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = Path(td) / "Трек.mp3"
            fpath.write_bytes(bytes(range(250)))

            seen_ranges: list[str] = []
            seen_disps: list[str] = []
            calls = {"n": 0}

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/uploads":
                    return httpx.Response(200, json={"url": "https://fu.oneme.ru/up/123"})
                calls["n"] += 1
                cr = request.headers["Content-Range"]
                seen_ranges.append(cr)
                seen_disps.append(request.headers["Content-Disposition"])
                if calls["n"] == 2:
                    return httpx.Response(503, json={"message": "temporary upstream error"})
                if cr.startswith("bytes 0-99/250"):
                    return httpx.Response(201, json={"fileId": 1, "token": "intermediate_tok"})
                if cr.startswith("bytes 100-199/250"):
                    return httpx.Response(201, json={"fileId": 1, "token": "intermediate_tok_2"})
                return httpx.Response(200, json={"fileId": 1, "token": "final_tok_ok"})

            transport = httpx.MockTransport(handler)
            mc = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=transport),
                media_http_client=httpx.AsyncClient(transport=transport),
            )

            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 100), \
                 mock.patch.object(self.cl, "RESUMABLE_CHUNK_BYTES", 100), \
                 mock.patch.object(self.cl.asyncio, "sleep", new=mock.AsyncMock()):
                res = asyncio.run(mc.upload_media(fpath, media_type="file"))
                asyncio.run(mc.close())

            self.assertEqual(res["token"], "final_tok_ok")
            self.assertEqual(
                seen_ranges,
                [
                    "bytes 0-99/250",
                    "bytes 100-199/250",  # 503 -> retried!
                    "bytes 100-199/250",
                    "bytes 200-249/250",
                ],
            )
            self.assertTrue(all("filename*=UTF-8''" in d for d in seen_disps))

    def test_resumable_intermediate_json_does_not_override_step1_token_on_plaintext_final(self):
        """REV-P1-002 regression: intermediate 201 JSON token must not leak when final 200 is plain text."""
        with tempfile.TemporaryDirectory() as td:
            fpath = Path(td) / "song.mp3"
            fpath.write_bytes(b"M" * 220)

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/uploads":
                    return httpx.Response(
                        200, json={"url": "https://omu.okcdn.ru/up/audio1", "token": "step1_audio_tok"}
                    )
                cr = request.headers["Content-Range"]
                if cr.endswith("219/220"):
                    return httpx.Response(200, text="0-219/220")
                return httpx.Response(201, json={"token": "stale_intermediate_tok"})

            transport = httpx.MockTransport(handler)
            mc = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=transport),
                media_http_client=httpx.AsyncClient(transport=transport),
            )
            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 100), \
                 mock.patch.object(self.cl, "RESUMABLE_CHUNK_BYTES", 100):
                res = asyncio.run(mc.upload_media(fpath, media_type="audio", mime_type="audio/mpeg"))
                asyncio.run(mc.close())
            self.assertEqual(res["token"], "step1_audio_tok")

    def test_resumable_final_201_nonretryable_4xx_429_request_error_and_truncation(self):
        """Cover final HTTP 201 rejection, 429 Retry-After, RequestError retry, non-retryable 4xx, and truncation."""
        with tempfile.TemporaryDirectory() as td:
            fpath = Path(td) / "data.bin"
            fpath.write_bytes(b"A" * 200)

            # 1. Final chunk returning 201 must fail immediately (non-retryable, 1 attempt)
            final_attempts = {"n": 0}

            def handler_201_final(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/uploads":
                    return httpx.Response(200, json={"url": "https://fu.oneme.ru/up/1"})
                if request.headers["Content-Range"].endswith("199/200"):
                    final_attempts["n"] += 1
                    return httpx.Response(201, json={"token": "incomplete"})
                return httpx.Response(201, json={})

            t1 = httpx.MockTransport(handler_201_final)
            mc1 = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t1),
                media_http_client=httpx.AsyncClient(transport=t1),
            )
            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 50), \
                 mock.patch.object(self.cl, "RESUMABLE_CHUNK_BYTES", 100):
                with self.assertRaises(self.cl.MaxApiError) as cm:
                    asyncio.run(mc1.upload_media(fpath, media_type="file"))
                asyncio.run(mc1.close())
            self.assertEqual(cm.exception.status_code, 201)
            self.assertFalse(cm.exception.retryable)
            self.assertEqual(final_attempts["n"], 1)

            # 2. HTTP 429 with Retry-After + httpx.RequestError retry cleanly
            sleeps: list[float] = []

            async def fake_sleep(s: float) -> None:
                sleeps.append(s)

            seq = {"n": 0}

            def handler_retries(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/uploads":
                    return httpx.Response(200, json={"url": "https://fu.oneme.ru/up/2"})
                seq["n"] += 1
                if seq["n"] == 1:
                    return httpx.Response(429, headers={"Retry-After": "3.5"}, json={"message": "slow down"})
                if seq["n"] == 2:
                    raise httpx.ConnectError("transient reset", request=request)
                if request.headers["Content-Range"].endswith("199/200"):
                    return httpx.Response(200, json={"token": "ok_after_retries"})
                return httpx.Response(201, json={})

            t2 = httpx.MockTransport(handler_retries)
            mc2 = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t2),
                media_http_client=httpx.AsyncClient(transport=t2),
            )
            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 50), \
                 mock.patch.object(self.cl, "RESUMABLE_CHUNK_BYTES", 100), \
                 mock.patch.object(self.cl.asyncio, "sleep", side_effect=fake_sleep):
                res = asyncio.run(mc2.upload_media(fpath, media_type="file"))
                asyncio.run(mc2.close())
            self.assertEqual(res["token"], "ok_after_retries")
            self.assertEqual(sleeps, [3.5, 2.0])

            # 3. Non-retryable 403 fails on attempt 1 without sleeping
            err_calls = {"n": 0}

            def handler_403(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/uploads":
                    return httpx.Response(200, json={"url": "https://fu.oneme.ru/up/3"})
                err_calls["n"] += 1
                return httpx.Response(403, json={"message": "File extension is forbidden"})

            t3 = httpx.MockTransport(handler_403)
            mc3 = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t3),
                media_http_client=httpx.AsyncClient(transport=t3),
            )
            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 50), \
                 mock.patch.object(self.cl, "RESUMABLE_CHUNK_BYTES", 100):
                with self.assertRaises(self.cl.MaxApiError) as cm403:
                    asyncio.run(mc3.upload_media(fpath, media_type="file"))
                asyncio.run(mc3.close())
            self.assertEqual(err_calls["n"], 1)
            self.assertFalse(cm403.exception.retryable)

            # 4. File truncated mid-upload raises non-retryable MaxApiError
            t4 = httpx.MockTransport(lambda req: httpx.Response(201, json={}))
            mc4 = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t4),
                media_http_client=httpx.AsyncClient(transport=t4),
            )

            async def run_trunc():
                try:
                    await mc4._upload_resumable(
                        {"url": "https://fu.oneme.ru/up/4"},
                        path=fpath,
                        total_size=500,  # > actual 200 bytes -> read at offset 200 returns b""
                        filename="data.bin",
                        content_type="application/octet-stream",
                        media_type="file",
                        chunk_bytes=200,
                    )
                finally:
                    await mc4.close()

            with self.assertRaises(self.cl.MaxApiError) as cm_trunc:
                asyncio.run(run_trunc())
            self.assertFalse(cm_trunc.exception.retryable)
            self.assertIn("truncated", str(cm_trunc.exception).lower())

    def test_upload_media_size_caps_and_multipart_vs_resumable_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = Path(td) / "sample.bin"
            fpath.write_bytes(b"X" * 100)
            seen_ct: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/uploads":
                    return httpx.Response(200, json={"url": "https://fu.oneme.ru/up/d", "token": "t1"})
                seen_ct.append(request.headers.get("Content-Type", ""))
                return httpx.Response(200, json={"token": "t_ok"})

            t = httpx.MockTransport(handler)
            mc = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t),
                media_http_client=httpx.AsyncClient(transport=t),
            )

            # <= threshold -> multipart; > threshold -> resumable
            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 100):
                asyncio.run(mc.upload_media(fpath, media_type="file"))
            with mock.patch.object(self.cl, "RESUMABLE_UPLOAD_THRESHOLD_BYTES", 99), \
                 mock.patch.object(self.cl, "RESUMABLE_CHUNK_BYTES", 100):
                asyncio.run(mc.upload_media(fpath, media_type="file"))
            self.assertTrue(seen_ct[0].startswith("multipart/form-data"), seen_ct)
            self.assertEqual(seen_ct[1], "application/octet-stream")

            # Enforce per-type hard caps: image 50 MB, audio 256 MB, video/file 2 GB default & 4 GB hard cap
            for mtype, bad_size, req_max in (
                ("image", 50_000_001, 4_000_000_000),
                ("audio", 256_000_001, 4_000_000_000),
                ("video", 2_000_000_001, None),
                ("file", 4_000_000_001, 9_000_000_000),
            ):
                fake_stat = mock.MagicMock()
                fake_stat.st_size = bad_size
                with mock.patch.object(Path, "stat", return_value=fake_stat), \
                     mock.patch.object(Path, "is_file", return_value=True):
                    with self.assertRaises(self.cl.MaxApiError, msg=f"{mtype} {bad_size}"):
                        asyncio.run(mc.upload_media(fpath, media_type=mtype, max_bytes=req_max))

            # Allowed up to 4 GB when explicitly configured for file/video
            fake_stat_3gb = mock.MagicMock()
            fake_stat_3gb.st_size = 3_000_000_000
            with mock.patch.object(Path, "stat", return_value=fake_stat_3gb), \
                 mock.patch.object(Path, "is_file", return_value=True), \
                 mock.patch.object(mc, "_upload_resumable", new=mock.AsyncMock(return_value={"token": "t3g"})) as m_res:
                res = asyncio.run(mc.upload_media(fpath, media_type="file", max_bytes=4_000_000_000))
                self.assertEqual(res["token"], "t3g")
                m_res.assert_awaited_once()
            asyncio.run(mc.close())

    def test_empty_file_and_ssrf_and_invalid_chunk_bytes_guard(self):
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "empty.mp3"
            empty.write_bytes(b"")
            mc = self.cl.MaxClient("tok")
            with self.assertRaises(self.cl.MaxApiError):
                asyncio.run(mc.upload_media(empty, media_type="audio"))

            small = Path(td) / "ok.bin"
            small.write_bytes(b"12345")
            with self.assertRaises(self.cl.MaxApiError):
                asyncio.run(
                    mc._upload_resumable(
                        {"url": "https://evil.example.com/upload"},
                        path=small,
                        total_size=5,
                        filename="ok.bin",
                        content_type="application/octet-stream",
                        media_type="file",
                    )
                )
            with self.assertRaises(ValueError):
                asyncio.run(
                    mc._upload_resumable(
                        {"url": "https://fu.oneme.ru/up/1"},
                        path=small,
                        total_size=5,
                        filename="ok.bin",
                        content_type="application/octet-stream",
                        media_type="file",
                        chunk_bytes=0,
                    )
                )
            asyncio.run(mc.close())

    def test_adapter_init_inbound_vs_outbound_limits(self):
        """Inbound _media_max_bytes defaults & caps at 500 MB while outbound _upload_max_bytes allows 2-4 GB."""
        with tempfile.TemporaryDirectory() as td:
            # Default inbound is 500 MB
            cfg_def = types.SimpleNamespace(
                token="tok",
                extra={
                    "inbox_path": str(Path(td) / "inbox0.sqlite3"),
                    "marker_path": str(Path(td) / "marker0.sqlite3"),
                    "target_path": str(Path(td) / "targets0.sqlite3"),
                },
            )
            with mock.patch.object(self.ad, "Platform", None), \
                 mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MAX_MEDIA_MAX_BYTES", None)
                os.environ.pop("MAX_UPLOAD_MAX_BYTES", None)
                ad_def = self.ad.MaxAdapter(cfg_def)
            self.assertEqual(ad_def._media_max_bytes, 500_000_000)
            self.assertEqual(ad_def._upload_max_bytes, 2_000_000_000)

            # Excessive inbound capped at 500 MB, outbound capped at 4 GB
            cfg = types.SimpleNamespace(
                token="tok",
                extra={
                    "media_max_bytes": 999_999_999,
                    "upload_max_bytes": 4_000_000_000,
                    "inbox_path": str(Path(td) / "inbox.sqlite3"),
                    "marker_path": str(Path(td) / "marker.sqlite3"),
                    "target_path": str(Path(td) / "targets.sqlite3"),
                },
            )
            with mock.patch.object(self.ad, "Platform", None):
                ad = self.ad.MaxAdapter(cfg)
            self.assertEqual(ad._media_max_bytes, 500_000_000)
            self.assertEqual(ad._upload_max_bytes, 4_000_000_000)
            self.assertEqual(ad._upload_limit_for("image"), 50_000_000)
            self.assertEqual(ad._upload_limit_for("audio"), 256_000_000)
            self.assertEqual(ad._upload_limit_for("video"), 250_000_000)
            self.assertEqual(ad._upload_limit_for("file"), 4_000_000_000)

    def test_inbound_500mb_streaming_vs_50mb_in_memory_and_file_cache(self):
        """Streaming download_media_to_file allows up to 500 MB; in-memory download_media stays capped at 50 MB."""
        with tempfile.TemporaryDirectory() as td:
            # 1. In-memory download_media rejects Content-Length > 50 MB even when max_bytes=500 MB
            t_mem = httpx.MockTransport(
                lambda req: httpx.Response(200, headers={"Content-Length": str(50_000_001)}, content=b"x")
            )
            mc_mem = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t_mem),
                media_http_client=httpx.AsyncClient(transport=t_mem),
            )

            async def run_mem():
                try:
                    await mc_mem.download_media("https://fu.oneme.ru/f/1", max_bytes=500_000_000)
                finally:
                    await mc_mem.close()

            with self.assertRaises(self.cl.MaxApiError):
                asyncio.run(run_mem())

            # 2. Streaming download_media_to_file accepts Content-Length between 50 MB and 500 MB (e.g. 300 MB header),
            #    rejects > 500 MB (even if caller asks 900 MB), and deletes partial file on overflow!
            def handler_dl(req: httpx.Request) -> httpx.Response:
                if req.url.path == "/ok300":
                    return httpx.Response(
                        200,
                        headers={"Content-Length": "300000000", "Content-Type": "video/mp4"},
                        content=b"MP4DATA",
                    )
                if req.url.path == "/too_big":
                    return httpx.Response(
                        200,
                        headers={"Content-Length": "500000001", "Content-Type": "application/octet-stream"},
                        content=b"X",
                    )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/octet-stream"},
                    content=b"Z" * 2048,
                )

            t_dl = httpx.MockTransport(handler_dl)
            mc_dl = self.cl.MaxClient(
                "tok",
                http_client=httpx.AsyncClient(base_url="https://platform-api2.max.ru", transport=t_dl),
                media_http_client=httpx.AsyncClient(transport=t_dl),
            )
            dest_ok = Path(td) / "ok.part"
            dest_big = Path(td) / "big.part"
            dest_ovf = Path(td) / "ovf.part"

            async def run_dl():
                try:
                    sz, mime = await mc_dl.download_media_to_file("https://fu.oneme.ru/ok300", dest_ok)
                    self.assertEqual((sz, mime), (7, "video/mp4"))
                    with self.assertRaises(self.cl.MaxApiError):
                        await mc_dl.download_media_to_file(
                            "https://fu.oneme.ru/too_big", dest_big, max_bytes=900_000_000
                        )
                    with self.assertRaises(self.cl.MaxApiError):
                        await mc_dl.download_media_to_file(
                            "https://fu.oneme.ru/ovf", dest_ovf, max_bytes=1024
                        )
                finally:
                    await mc_dl.close()

            asyncio.run(run_dl())
            self.assertTrue(dest_ok.exists())
            self.assertFalse(dest_big.exists())
            self.assertFalse(dest_ovf.exists())

    def test_native_cache_limits(self):
        pytest.importorskip('gateway.platforms.base')
        with tempfile.TemporaryDirectory() as td:
            # file_cache.cache_media_file honors max_bytes=500 MB for video/audio while keeping image <= 50 MB
            fc = file_cache
            src_vid = Path(td) / "clip.mp4"
            src_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
            src_img = Path(td) / "huge.png"
            src_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

            from gateway.platforms import base as hermes_base
            import tools.credential_files as hermes_cred_files

            real_stat = Path.stat
            cache_dir = Path(td) / "vcache"
            cache_dir.mkdir()

            def fake_stat_350mb(p, *a, **kw):
                st = real_stat(p, *a, **kw)
                if p == src_vid:
                    m = mock.MagicMock(wraps=st)
                    m.st_size = 350_000_000  # > 128 MiB core default, <= 500 MB MAX streaming cap
                    return m
                if p == src_img:
                    m = mock.MagicMock(wraps=st)
                    m.st_size = 60_000_000   # > 50 MB image cap!
                    return m
                return st

            with mock.patch.object(Path, "stat", fake_stat_350mb), \
                 mock.patch.object(hermes_base, "get_video_cache_dir", return_value=cache_dir), \
                 mock.patch.object(hermes_cred_files, "to_agent_visible_cache_path", side_effect=lambda p: p):
                cached, final_path = fc.cache_media_file(
                    src_vid, filename="clip.mp4", mime_type="video/mp4", default_kind="video", max_bytes=500_000_000
                )
                self.assertEqual(cached.media_type, "video/mp4")
                self.assertEqual(cached.kind, "video")
                self.assertTrue(final_path.exists())
                # Video > 500 MB must still be rejected
                with self.assertRaises(ValueError):
                    fc.cache_media_file(
                        src_vid, filename="clip.mp4", mime_type="video/mp4", default_kind="video", max_bytes=300_000_000
                    )
                # Image > 50 MB must be rejected even if passed max_bytes=500 MB and default_kind="file"
                with self.assertRaises(ValueError):
                    fc.cache_media_file(
                        src_img, filename="huge.png", mime_type="image/png", default_kind="file", max_bytes=500_000_000
                    )

    def test_populate_media_caps_images_at_50mb_allows_500mb_files_and_legacy_cache_double(self):
        """Inbound image stays capped at 50 MB, file/video get 500 MB, legacy monkeypatched _cache_media_file works."""
        with tempfile.TemporaryDirectory() as td:
            ad = self.ad.MaxAdapter.__new__(self.ad.MaxAdapter)
            ad._media_max_bytes = 500_000_000
            ad._upload_max_bytes = 2_000_000_000
            ad._client = mock.MagicMock()
            seen_dl_limits: list[tuple[str, int]] = []

            async def fake_dl(url, dest, *, max_bytes, allowed_hosts=None):
                seen_dl_limits.append((url, max_bytes))
                Path(dest).write_bytes(b"PAYLOAD")
                return 7, "application/octet-stream"

            ad._client.download_media_to_file = fake_dl

            # Legacy test double that intentionally omits max_bytes kwarg
            legacy_calls: list[str] = []

            def legacy_cache(source, *, filename, mime_type, default_kind):
                legacy_calls.append(filename)
                return types.SimpleNamespace(
                    path=str(source), media_type=default_kind, context_note=lambda: f"[{filename}]"
                ), Path(source)

            msg = types.SimpleNamespace(
                chat_id="42",
                attachments=[
                    {"type": "image", "payload": {"url": "https://iu.oneme.ru/img"}, "filename": "a.jpg"},
                    {"type": "file", "payload": {"url": "https://fu.oneme.ru/big"}, "filename": "big.zip"},
                ],
            )
            event = types.SimpleNamespace(text="", media_urls=[], media_types=[], metadata={})

            with mock.patch.object(self.ad, "_max_home", return_value=Path(td)), \
                 mock.patch.object(self.ad, "_cache_media_file", legacy_cache), \
                 mock.patch.object(self.ad, "validate_image_dimensions"):
                asyncio.run(ad._populate_message_media(msg, event))

            self.assertEqual(
                seen_dl_limits,
                [("https://iu.oneme.ru/img", 50_000_000), ("https://fu.oneme.ru/big", 500_000_000)],
            )
            self.assertEqual(legacy_calls, ["a.jpg", "big.zip"])

            # Remote send_image must also cap download at 50 MB even when _media_max_bytes is 500 MB
            seen_dl_limits.clear()
            ad._client.upload_media = mock.AsyncMock(return_value={"token": "t_img"})
            ad._send_attachment_with_caption = mock.AsyncMock(
                return_value=self.ad.SendResult(success=True, message_id="mid.img")
            )
            with mock.patch.object(self.ad, "_max_home", return_value=Path(td)), \
                 mock.patch.object(self.ad, "is_allowed_outbound_media_url", return_value=True):
                res = asyncio.run(ad.send_image("42", "https://example.com/pic.jpg"))
            self.assertTrue(res.success)
            self.assertEqual(seen_dl_limits, [("https://example.com/pic.jpg", 50_000_000)])

    def test_adapter_not_ready_fallback_and_no_infinite_recursion(self):
        ad = self.ad.MaxAdapter.__new__(self.ad.MaxAdapter)
        ad._upload_max_bytes = 2_000_000_000
        self.assertTrue(
            self.ad._is_unsupported_audio_error(
                self.cl.MaxApiError("MAX API 400: audio duration limit exceeded", status_code=400)
            )
        )

        with tempfile.TemporaryDirectory() as td:
            # 1. Audio & video fallback succeed
            for src_name, mtype in (("track.mp3", "audio"), ("clip.mp4", "video")):
                fpath = Path(td) / src_name
                fpath.write_bytes(b"DATA" * 64)
                ad._client = mock.MagicMock()
                upload_types: list[str] = []

                async def fake_upload(path, **kwargs):
                    upload_types.append(kwargs["media_type"])
                    return {"token": f"tok_{kwargs['media_type']}"}

                ad._client.upload_media = fake_upload
                ad._validated_media_path = lambda p: Path(p)
                send_calls: list[str] = []

                async def fake_send_with_caption(chat_id, attachment, **kwargs):
                    send_calls.append(attachment["type"])
                    if attachment["type"] == mtype:
                        return self.ad.SendResult(
                            success=False,
                            error="MAX API 400: attachment.not.ready",
                            error_kind="attachment_not_ready",
                        )
                    return self.ad.SendResult(success=True, message_id=f"mid.{mtype}.fallback")

                ad._send_attachment_with_caption = fake_send_with_caption
                res = asyncio.run(ad._send_local_attachment("42", fpath, media_type=mtype))
                self.assertTrue(res.success)
                self.assertEqual(res.message_id, f"mid.{mtype}.fallback")
                self.assertEqual(upload_types, [mtype, "file"])
                self.assertEqual(send_calls, [mtype, "file"])

            # 2. Recursion guard: if fallback "file" ALSO returns attachment_not_ready, stop after 2 calls!
            fpath = Path(td) / "stuck.mp3"
            fpath.write_bytes(b"DATA" * 64)
            ad._client = mock.MagicMock()
            rec_uploads: list[str] = []

            async def fake_upload_rec(path, **kwargs):
                rec_uploads.append(kwargs["media_type"])
                return {"token": f"tok_{kwargs['media_type']}"}

            ad._client.upload_media = fake_upload_rec
            ad._validated_media_path = lambda p: Path(p)

            async def always_not_ready(chat_id, attachment, **kwargs):
                return self.ad.SendResult(
                    success=False,
                    error="MAX API 400: attachment.not.ready",
                    error_kind="attachment_not_ready",
                )

            ad._send_attachment_with_caption = always_not_ready
            res = asyncio.run(ad._send_local_attachment("42", fpath, media_type="audio"))
            self.assertFalse(res.success)
            self.assertEqual(res.error_kind, "attachment_not_ready")
            self.assertEqual(rec_uploads, ["audio", "file"])

    def test_audio_over_256mb_auto_downgrades_to_file_before_upload(self):
        ad = self.ad.MaxAdapter.__new__(self.ad.MaxAdapter)
        ad._upload_max_bytes = 2_000_000_000
        with tempfile.TemporaryDirectory() as td:
            fpath = Path(td) / "huge.wav"
            fpath.write_bytes(b"RIFF" * 10)
            ad._client = mock.MagicMock()
            seen: list[tuple[str, int]] = []

            async def fake_upload(path, **kwargs):
                seen.append((kwargs["media_type"], kwargs["max_bytes"]))
                return {"token": "tok_file"}

            ad._client.upload_media = fake_upload
            ad._validated_media_path = lambda p: Path(p)

            async def fake_send(chat_id, attachment, **kwargs):
                return self.ad.SendResult(success=True, message_id="mid.huge.1")

            ad._send_attachment_with_caption = fake_send

            fake_stat = mock.MagicMock()
            fake_stat.st_size = 300_000_000
            with mock.patch.object(Path, "stat", return_value=fake_stat):
                res = asyncio.run(ad._send_local_attachment("42", fpath, media_type="audio"))
            self.assertTrue(res.success)
            self.assertEqual(seen, [("file", 2_000_000_000)])

    def test_send_media_files_upload_fallback_and_mixed_batch_fallback(self):
        """REV-P1-001 + REV-P1-003: _send_media_files handles unsupported audio upload & mixed image+video fallback."""
        ad = self.ad.MaxAdapter.__new__(self.ad.MaxAdapter)
        ad._upload_max_bytes = 2_000_000_000
        ad._target_type_for = lambda cid, meta=None: "user"
        ad._rate_limiter = mock.MagicMock()
        ad._rate_limiter.acquire = mock.AsyncMock()
        ad._notify_media_delivery_issue = mock.AsyncMock()

        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "pic.jpg"
            vid = Path(td) / "movie.mp4"
            aud = Path(td) / "voice.ogg"
            for p in (img, vid, aud):
                p.write_bytes(b"CONTENT" * 16)

            uploaded: list[tuple[str, str]] = []
            sent_payloads: list[tuple[str, list[str]]] = []

            async def fake_upload(path, *, media_type, **kwargs):
                uploaded.append((Path(path).name, media_type))
                if Path(path).name == "voice.ogg" and media_type == "audio":
                    raise self.cl.MaxApiError("MAX API 415: unsupported audio format", status_code=415)
                return {"token": f"tok_{Path(path).name}_{media_type}"}

            async def fake_send(chat_id, text, *, target_type="user", link=None, attachments=None, **kwargs):
                types_list = [a["type"] for a in (attachments or [])]
                sent_payloads.append((text, types_list))
                if "video" in types_list:
                    raise self.cl.MaxApiError("MAX API 400: attachment.not.ready", status_code=400, code="attachment.not.ready")
                return {"message": {"body": {"mid": f"mid.{len(sent_payloads)}"}}}

            ad._client = mock.MagicMock()
            ad._client.upload_media = fake_upload
            ad._client.send_message = fake_send

            with mock.patch.object(self.rl.asyncio, "sleep", new=mock.AsyncMock()):
                res = asyncio.run(
                    ad._send_media_files("42", "Caption!", [str(img), str(vid), str(aud)])
                )

            self.assertTrue(res.success, res)
            # voice.ogg failed audio upload -> fell back to file; movie.mp4 failed batch send -> pic sent alone + movie sent as file
            self.assertIn(("voice.ogg", "audio"), uploaded)
            self.assertIn(("voice.ogg", "file"), uploaded)
            self.assertIn(("movie.mp4", "video"), uploaded)
            self.assertIn(("movie.mp4", "file"), uploaded)
            # Verify image was sent with caption, movie fallback was sent separately as file with empty caption (no dup!)
            self.assertIn(("Caption!", ["image"]), sent_payloads)
            self.assertIn(("", ["file"]), sent_payloads)
            # Verify both fallback user notices were emitted
            texts = [t for t, a in sent_payloads if not a]
            self.assertIn(self.ad.UNSUPPORTED_AUDIO_FALLBACK_MESSAGE, texts)
            self.assertIn(self.ad.MEDIA_NOT_READY_FALLBACK_MESSAGE, texts)

    def test_standalone_send_multi_video_fallback_and_recursion_guard(self):
        """REV-P1-003 + recursion guard: standalone_send splits multi-video batch into individual file fallbacks."""
        with tempfile.TemporaryDirectory() as td:
            v1 = Path(td) / "v1.mp4"
            v2 = Path(td) / "v2.mp4"
            for p in (v1, v2):
                p.write_bytes(b"MP4" * 32)
            target_db = Path(td) / "targets.sqlite3"
            pconfig = types.SimpleNamespace(token="tok_s", extra={"target_path": str(target_db)})

            uploaded: list[tuple[str, str, int]] = []
            sent: list[tuple[str, list[str]]] = []

            class FakeClient:
                def __init__(self, *args, **kwargs):
                    pass

                async def upload_media(self, path, *, media_type, max_bytes=None, mime_type=None, filename=None):
                    uploaded.append((Path(path).name, media_type, int(max_bytes or 0)))
                    return {"token": f"tok_{Path(path).name}_{media_type}"}

                async def send_message(self, chat_id, text, *, target_type="user", attachments=None, **kwargs):
                    types_list = [a["type"] for a in (attachments or [])]
                    sent.append((text, types_list))
                    if "video" in types_list:
                        raise self.err("MAX API 400: attachment.not.ready", status_code=400, code="attachment.not.ready")
                    return {"message": {"body": {"mid": f"mid.{len(sent)}"}}}

                async def close(self):
                    pass

            FakeClient.err = self.cl.MaxApiError

            with mock.patch.object(self.ad, "MaxClient", FakeClient), \
                 mock.patch.object(self.ad.BasePlatformAdapter, "validate_media_delivery_path", side_effect=lambda p: str(p)), \
                 mock.patch.object(self.rl.asyncio, "sleep", new=mock.AsyncMock()):
                res = asyncio.run(
                    self.ad.standalone_send(pconfig, "42", "Two videos", media_files=[str(v1), str(v2)])
                )

            self.assertTrue(res.get("success"), res)
            self.assertEqual(
                uploaded,
                [
                    ("v1.mp4", "video", 250_000_000),
                    ("v2.mp4", "video", 250_000_000),
                    ("v1.mp4", "file", 2_000_000_000),
                    ("v2.mp4", "file", 2_000_000_000),
                ],
            )
            # First fallback file carries caption, second carries "", never combined in one message!
            file_sends = [(t, a) for t, a in sent if a == ["file"]]
            self.assertEqual(file_sends, [("Two videos", ["file"]), ("", ["file"])])

            # Recursion guard: if fallback "file" also raises attachment.not.ready, standalone_send terminates cleanly!
            class AlwaysFailClient(FakeClient):
                async def send_message(self, chat_id, text, *, target_type="user", attachments=None, **kwargs):
                    raise self.err("MAX API 400: attachment.not.ready", status_code=400, code="attachment.not.ready")

            with mock.patch.object(self.ad, "MaxClient", AlwaysFailClient), \
                 mock.patch.object(self.ad.BasePlatformAdapter, "validate_media_delivery_path", side_effect=lambda p: str(p)), \
                 mock.patch.object(self.rl.asyncio, "sleep", new=mock.AsyncMock()):
                fail_res = asyncio.run(
                    self.ad.standalone_send(pconfig, "42", "Stuck", media_files=[str(v1)])
                )
            self.assertIn("error", fail_res)

    def test_yaml_upload_and_download_limits(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MAX_UPLOAD_MAX_BYTES", None)
            os.environ.pop("MAX_MEDIA_MAX_BYTES", None)
            res = self.ad.apply_yaml_config(
                {},
                {"extra": {"upload_max_bytes": 4_000_000_000, "media_max_bytes": 50_000_000}},
            )
            self.assertEqual(os.environ.get("MAX_UPLOAD_MAX_BYTES"), "4000000000")
            self.assertEqual(str(res.get("upload_max_bytes")), "4000000000")


@pytest.mark.asyncio
async def test_long_readiness_budget_does_not_extend_rate_limit(monkeypatch):
    sent = mock.AsyncMock(side_effect=client.MaxApiError("rate", status_code=429, retry_after=0.1))
    sleep = mock.AsyncMock()
    monkeypatch.setattr(rate_limit.asyncio, "sleep", sleep)
    monkeypatch.setattr(rate_limit.random, "uniform", lambda *_: 0)
    with pytest.raises(client.MaxApiError):
        await rate_limit.with_backoff(sent, is_rate_limit=adapter._is_media_send_retryable,
                                     extract_retry_after=adapter._media_retry_after, max_attempts=5,
                                     attachment_not_ready_attempts=rate_limit.ATTACHMENT_NOT_READY_MAX_ATTEMPTS)
    assert sent.await_count == 5
    assert sleep.await_args_list == [mock.call(0.1)] * 4


def test_ambiguous_post_is_never_retried_or_replaced_with_file():
    err = client.MaxApiError("synthetic", status_code=503, code="attachment.not.ready", outcome_uncertain=True)
    assert not adapter._is_media_send_retryable(err)
    batch = [{"type": "video", "payload": {"token": "fixture"}}]
    assert adapter._split_fallback_batch(batch, err, {"fixture": "example.mp4"}) == ([], [], False)


@pytest.mark.asyncio
async def test_real_chunk_size_and_bounded_allocations(tmp_path):
    size = client.RESUMABLE_CHUNK_BYTES
    path = tmp_path / "sample.bin"
    with path.open("wb") as stream:
        stream.truncate(4 * size + 1)
    lengths = []

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert "authorization" not in request.headers
            length = 0
            async for data in request.stream:
                length += len(data)
            assert int(request.headers["Content-Length"]) == length
            lengths.append(length)
            return httpx.Response(200, json={"token": "synthetic"}) if length == 1 else httpx.Response(201)

    async with httpx.AsyncClient(transport=Transport()) as media:
        cli = client.MaxClient("synthetic-offline", media_http_client=media)
        tracemalloc.start()
        try:
            result = await cli._upload_resumable({"url": "https://fu.oneme.ru/upload"},
                                                 path=path, total_size=path.stat().st_size,
                                                 filename=path.name, content_type="application/octet-stream",
                                                 media_type="file")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            await cli.close()
    assert result["token"] == "synthetic"
    assert lengths == [size] * 4 + [1]
    assert peak < size + 4 * 1024 * 1024
