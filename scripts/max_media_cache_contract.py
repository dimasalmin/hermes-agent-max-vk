"""Compare MAX file-backed cache to an isolated, previously supported Hermes."""
from __future__ import annotations

import argparse
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import tracemalloc


def _no_network(event, _args):
    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.bind'}:
        raise RuntimeError('MAX media cache contract prohibits network access')


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--hermes-root', type=Path, required=True)
    parser.add_argument('--plugin-dir', type=Path, default=Path(__file__).resolve().parents[1] / 'plugins/max')
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.hermes_root.resolve()))
    sys.addaudithook(_no_network)
    with tempfile.TemporaryDirectory(prefix='max-file-contract-') as directory:
        os.environ['HERMES_HOME'] = directory
        os.environ['HERMES_DOTENV_DISABLED'] = '1'
        root = Path(directory)
        spec = importlib.util.spec_from_file_location('max_cache_contract', args.plugin_dir / '__init__.py',
            submodule_search_locations=[str(args.plugin_dir)])
        if spec is None or spec.loader is None:
            raise RuntimeError('MAX plugin cannot be imported')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        from gateway.platforms.base import cache_media_bytes
        from PIL import Image
        image = BytesIO()
        Image.new('RGB', (3, 3), 'red').save(image, format='PNG')
        samples = [('image', 'картинка.png', 'image/png', image.getvalue()),
                   ('audio', 'sample.ogg', 'audio/ogg', b'OggS' + b'x' * 100),
                   ('video', 'sample.mp4', 'video/mp4', b'\x00\x00\x00\x18ftypisom' + b'x' * 100),
                   ('file', 'документ.txt', 'text/plain', 'контроль'.encode())]
        for kind, filename, mime, payload in samples:
            source = root / ('source-' + kind)
            source.write_bytes(payload)
            before = cache_media_bytes(payload, filename=filename, mime_type=mime, default_kind=kind)
            result = module.adapter._cache_media_file(
                source, filename=filename, mime_type=mime, default_kind=kind, max_bytes=500_000_000,
            )
            assert before and result
            after, actual_path = result
            assert (after.kind, after.media_type, after.display_name) == (before.kind, before.media_type, before.display_name)
            assert actual_path.read_bytes() == payload
            assert Path(after.path).is_file()
        heic_result = 'not_tested_dependency_missing'
        if importlib.util.find_spec('pillow_heif') is not None:
            heic = BytesIO()
            Image.new('RGB', (3, 3), 'red').save(heic, format='HEIF')
            source = root / 'source-heic'
            source.write_bytes(heic.getvalue())
            native = cache_media_bytes(heic.getvalue(), filename='sample.heic',
                                       mime_type='image/heic', default_kind='image')
            streamed = module.adapter._cache_media_file(source, filename='sample.heic',
                                                        mime_type='image/heic', default_kind='image')
            assert bool(native) == bool(streamed)
            heic_result = 'accepted_by_both' if native else 'rejected_by_both'
        large = root / 'large-source'
        with large.open('wb') as stream:
            for _ in range(30):
                stream.write(b'x' * 1_000_000)
        tracemalloc.start()
        result = module.adapter._cache_media_file(large, filename='large.txt', mime_type='text/plain', default_kind='file')
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert result and result[1].stat().st_size == 30_000_000
        assert peak < 4_000_000, f'File cache allocated {peak} Python bytes'
        print(json.dumps({'native_cache_parity': len(samples), 'large_file_bytes': 30_000_000,
                          'peak_python_bytes': peak, 'heic_native_behavior': heic_result,
                          'network_access': 'prohibited'}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
