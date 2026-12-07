"""File-backed MAX ingress into Hermes' existing per-kind media caches."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any
from uuid import uuid4

from .client import DEFAULT_MEDIA_MAX_BYTES, MAX_INBOUND_MEDIA_HARD_CAP
from .media import validate_image_dimensions


def cache_media_file(
    source: Path,
    *,
    filename: str,
    mime_type: str,
    default_kind: str,
    max_bytes: int | None = None,
) -> tuple[Any, Path] | None:
    """Classify like Hermes' cache_media_bytes without loading the body into RAM."""
    from gateway.platforms import base
    from tools.credential_files import to_agent_visible_cache_path

    filename = Path(str(filename or '').replace('\\', '/')).name
    ext = base._resolve_media_ext(filename, mime_type)
    mime = (mime_type or '').lower()
    display = re.sub(r'[^\w.\- ]', '_', filename) if filename else (ext.lstrip('.') or 'file')
    size = source.stat().st_size
    with source.open('rb') as handle:
        head = handle.read(4096)
    media_kind, out_mime, safe_ext = 'document', '', ext
    for kind, table, default_ext, passthrough in (
        ('image', base.SUPPORTED_IMAGE_DOCUMENT_TYPES, '.jpg', True),
        ('video', base.SUPPORTED_VIDEO_TYPES, '.mp4', False),
        ('audio', base._AUDIO_MIME_TYPES, '.ogg', True),
    ):
        if mime.startswith(kind + '/') or ext in table or default_kind == kind:
            media_kind = kind
            safe_ext = ext if ext in table else default_ext
            out_mime = mime if passthrough and mime.startswith(kind + '/') else table[safe_ext]
            break
    if media_kind == 'image':
        img_limit = (
            min(max(1, int(max_bytes)), DEFAULT_MEDIA_MAX_BYTES)
            if max_bytes is not None
            else DEFAULT_MEDIA_MAX_BYTES
        )
        base.validate_inbound_media_size(size, media_type='image', max_bytes=img_limit)
    elif media_kind != 'document':
        if max_bytes is not None:
            bounded_limit = min(max(1, int(max_bytes)), MAX_INBOUND_MEDIA_HARD_CAP)
            base.validate_inbound_media_size(size, media_type=media_kind, max_bytes=bounded_limit)
        else:
            base.validate_inbound_media_size(size, media_type=media_kind)
    if media_kind == 'image':
        validate_image_dimensions(source, filename=filename)
        if not base._looks_like_image(head):
            return None
    if media_kind == 'audio':
        from tools.audio_container import sniff_audio_ext
        safe_ext = sniff_audio_ext(head, safe_ext)
    if media_kind == 'document':
        out_mime = base.SUPPORTED_DOCUMENT_TYPES.get(ext) or mime or 'application/octet-stream'
        safe_name = re.sub(r'[^\w.\- ]', '_', filename or ('document' + (ext or '.bin')))
        if safe_name in {'', '.', '..'}:
            safe_name = 'document.bin'
        final_name = f'doc_{uuid4().hex}_{safe_name}'
        cache_dir = base.get_document_cache_dir()
    else:
        final_name = f'{media_kind}_{uuid4().hex}{safe_ext}'
        cache_dir = getattr(base, f'get_{media_kind}_cache_dir')()
    fd, temporary = tempfile.mkstemp(prefix='.max-', suffix='.part', dir=str(cache_dir))
    temp_path, final_path = Path(temporary), Path(cache_dir) / final_name
    try:
        with os.fdopen(fd, 'wb') as output, source.open('rb') as input_file:
            shutil.copyfileobj(input_file, output, length=64 * 1024)
            output.flush()
        os.replace(temp_path, final_path)
        try:
            visible = to_agent_visible_cache_path(str(final_path))
            cached = base.CachedMedia(visible, out_mime, media_kind, display)
        except BaseException:
            final_path.unlink(missing_ok=True)
            raise
        return cached, final_path
    finally:
        temp_path.unlink(missing_ok=True)
