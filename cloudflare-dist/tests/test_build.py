import hashlib
import io
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from scripts import build as b


def digest(value):
    return hashlib.sha256(value).hexdigest()


class FakeGitHub:
    def __init__(self, resources):
        self.resources = resources
        self.budget = b.Budget(30)
        self.requests = []

    def fetching(self, name, size, operation):
        self.requests.append((name, size))
        with io.BytesIO(self.resources[name]) as stream:
            return operation(stream)


class BuildTest(unittest.TestCase):
    def test_exact_filename_and_boundary(self):
        self.assertEqual(b.Part(7, b.SPLIT, 'x').outputs(), (('part-0007.z', 25_165_824),))
        self.assertEqual(b.Part(7, b.SPLIT + 1, 'x').outputs(),
                         (('part-0007.z.0', 25_165_824), ('part-0007.z.1', 1)))
        with self.assertRaises(b.BuildError):
            b.Part(7, 2 * b.SPLIT + 1, 'x').outputs()

    def test_small_full_build_preserves_raw_metadata_and_assets(self):
        normal = b'plain compressed demo'
        large = b'0123456789' * 8
        files = {'menu.html': digest(b'menu'), 'engine/a.js': digest(b'abc')}
        meta = {'version': 1, 'parts': [
            {'size': len(normal), 'sha256': digest(normal), 'records': [{'path': 'menu.html', 'offset': 0, 'length': 4}]},
            {'size': len(large), 'sha256': digest(large), 'records': [{'path': 'engine/a.js', 'offset': 0, 'length': 3}]},
        ]}
        manifest = b'\n' + json.dumps(meta, indent=3).encode() + b' \n'
        catalog = json.dumps({'tag': b.TAG, 'files': files, 'manifestHash': digest(manifest)}, indent=1).encode() + b'\n'
        fake = FakeGitHub({'catalog.json': catalog, 'manifest.json': manifest, 'part-0000.z': normal, 'part-0001.z': large})
        selected = b.manifest_parts(b.parse_json(catalog, 'catalog'), b.parse_json(manifest, 'manifest'), 2)
        b.catalog_ok(b.parse_json(catalog, 'catalog'))
        with tempfile.TemporaryDirectory() as work, patch.object(b, 'SPLIT', 49), patch.object(b, 'copy_probe'):
            cx = Path(work) / 'dist'
            cat = b.fetch_metadata(fake, 'catalog.json', len(catalog), digest(catalog))
            man = b.fetch_metadata(fake, 'manifest.json', len(manifest), digest(manifest))
            b.build(fake, cx, cat, man, selected, jobs=2)
            tree = cx / 'game-source' / b.TAG
            self.assertEqual((tree.parent / 'catalog.json').read_bytes(), catalog)
            self.assertEqual((tree / 'manifest.json').read_bytes(), manifest)
            self.assertEqual((tree / 'part-0000.z').read_bytes(), normal)
            self.assertFalse((tree / 'part-0001.z').exists())
            first = (tree / 'part-0001.z.0').read_bytes()
            second = (tree / 'part-0001.z.1').read_bytes()
            self.assertEqual((len(first), len(second)), (49, 31))
            self.assertEqual(digest(first + second), digest(large))
            with self.assertRaisesRegex(b.BuildError, 'refusing to overwrite'):
                b.build(fake, cx, cat, man, selected, jobs=2)
            self.assertEqual((tree / 'part-0000.z').read_bytes(), normal)
            self.assertFalse(any(Path(work).glob('.blur-static-*')))

    def test_rejects_bad_hash_short_and_extra_bytes_without_leaking_part(self):
        intended = b'0123456789abcdef'
        part = b.Part(9, len(intended), digest(intended))
        for data, error in ((b'X' + intended[1:], 'SHA-256'), (intended[:-1], 'truncated'), (intended + b'X', 'trailing')):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as work, patch.object(b, 'SPLIT', 10):
                fake = FakeGitHub({part.name: data})
                with self.assertRaisesRegex(b.BuildError, error):
                    b.write_verified_part(fake, part, Path(work))
                self.assertEqual(list(Path(work).iterdir()), [])

    def test_metadata_size_sha_and_unique_records(self):
        raw = b'{"tag":"game-v2"}'
        fake = FakeGitHub({'catalog.json': raw})
        with self.assertRaisesRegex(b.BuildError, 'SHA-256'):
            b.fetch_metadata(fake, 'catalog.json', len(raw), '0' * 64)
        with self.assertRaisesRegex(b.BuildError, 'trailing'):
            b.fetch_metadata(fake, 'catalog.json', len(raw)-1, digest(raw[:-1]))
        with self.assertRaisesRegex(b.BuildError, 'duplicate'):
            b.parse_json(b'{"key":1,"key":2}', 'catalog')
        with self.assertRaisesRegex(b.BuildError, 'bad record bounds'):
            b.manifest_parts({'files': {'menu.html': '0' * 64}}, {'version': 1, 'parts': [
                {'size': 1, 'sha256': '0'*64, 'records': [{'path': 'menu.html', 'offset': 1, 'length': 1}]}
            ]}, 1)

    def test_probe_and_static_only_custom_domain(self):
        config = tomllib.loads((b.ROOT / 'wrangler.toml').read_text())
        self.assertEqual(config['name'], 'blur-files-probe')
        self.assertEqual(config['routes'], [{'pattern': 'blur-files.abdm.dpdns.org', 'custom_domain': True}])
        self.assertEqual(config['assets']['directory'], './dist')
        self.assertNotIn('main', config)
        self.assertNotIn('binding', config['assets'])
        with tempfile.TemporaryDirectory() as test:
            stage = Path(test)
            b.copy_probe(stage)
            with (stage / 'data-24m.bin').open('rb') as raw:
                self.assertEqual(hashlib.file_digest(raw, 'sha256').hexdigest(), b.PROBE_SHA)
            self.assertEqual((stage / 'data-24m.bin').stat().st_size, 25_165_824)
            rules = (stage / '_headers').read_text()
            self.assertEqual([x.strip() for x in rules.splitlines() if 'Access-Control-Allow-Origin:' in x],
                ['Access-Control-Allow-Origin: https://blur-web-launcher.vercel.app'])
            self.assertNotIn('Accept-Ranges:', rules)


if __name__ == '__main__':
    unittest.main()
