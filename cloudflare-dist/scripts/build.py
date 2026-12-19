#!/usr/bin/env python3
"""Build BLUR's pinned public game-v2 origin into a Worker Static Assets tree.

No dependency install, authentication, deployment, or full logical-file buffering.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import hashlib
import http.client
import json
from pathlib import Path
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
REPO = "kokoshneyne05/blur-game-files"
TAG = "game-v2"
CATALOG_URL = f"https://raw.githubusercontent.com/{REPO}/27c64225675ad8952302af92905867331237e069/catalog.json"
RELEASE_BASE = f"https://github.com/{REPO}/releases/download/{TAG}/"
CATALOG_SIZE = 311_854
CATALOG_SHA = "37811216ae2b21ae8993840613c3e47962be76d0ef987171fdde9a66d530cc37"
MANIFEST_SIZE = 250_139
EXPECTED_PARTS = 143
MIB = 1024 * 1024
SPLIT = 24 * MIB
CF_FILE_CAP = 25 * MIB
BLUR_PART_CAP = 32 * MIB + 65_536  # identical to the existing logical client manifest contract
PROBE_SHA = "78e8fecd08b0d4af9e790f614a0902da0dcbb9f90b6e21829edb4821d5f8fd53"
SHA = re.compile(r"[a-f0-9]{64}\Z")
CHUNK = 512 * 1024
RELEASE_CDN = frozenset({"release-assets.githubusercontent.com", "objects.githubusercontent.com"})


class BuildError(Exception):
    pass


class RetryableFetch(BuildError):
    pass


@dataclass(frozen=True)
class Part:
    index: int
    size: int
    sha256: str

    @property
    def name(self) -> str:
        return f"part-{self.index:04d}.z"

    def outputs(self) -> tuple[tuple[str, int], ...]:
        if self.size <= SPLIT:
            return ((self.name, self.size),)
        if self.size > 2 * SPLIT:
            raise BuildError(f"{self.name} needs more than two physical slices")
        return ((self.name + ".0", SPLIT), (self.name + ".1", self.size - SPLIT))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Budget:
    def __init__(self, seconds: int):
        self.until = time.monotonic() + seconds
        self.cancelled = threading.Event()

    def check(self) -> float:
        seconds = self.until - time.monotonic()
        if self.cancelled.is_set() or seconds <= 0:
            raise BuildError("build cancelled or time budget exhausted")
        return seconds

    def backoff(self, n: int) -> None:
        delay = min(self.check(), (1 << n) + random.random())
        self.cancelled.wait(delay)
        self.check()


class GitHub:
    """Strictly GET the pinned endpoints; a release can redirect to a GitHub CDN."""
    def __init__(self, budget: Budget, attempts: int = 4):
        self.budget = budget
        self.attempts = attempts

    def open(self, name: str, expected: int):
        catalog = name == "catalog.json"
        if not catalog and name != "manifest.json" and not re.fullmatch(r"part-[0-9]{4}\.z", name):
            raise BuildError("unknown release asset")
        url = CATALOG_URL if catalog else RELEASE_BASE + name
        opener = build_opener(NoRedirect())
        for hop in range(3):
            request = Request(url, method="GET", headers={
                "Accept-Encoding": "identity", "User-Agent": "BLUR-static-build/1.0",
            })
            try:
                reply = opener.open(request, timeout=min(24, self.budget.check()))
            except HTTPError as error:
                with error:
                    code, location = error.code, error.headers.get("Location")
                if code in {301, 302, 303, 307, 308} and not catalog and location and hop < 2:
                    next_url = urljoin(url, location)
                    next_parts = urlsplit(next_url)
                    if (next_parts.scheme != "https" or next_parts.netloc not in RELEASE_CDN
                            or next_parts.fragment or next_parts.username or next_parts.password):
                        raise BuildError(f"{name}: unexpected GitHub redirect") from None
                    url = next_url
                    continue
                if code in {408, 425, 429, 500, 502, 503, 504}:
                    raise RetryableFetch(f"{name}: upstream HTTP {code}") from None
                raise BuildError(f"{name}: upstream HTTP {code}") from None
            except (URLError, TimeoutError, ConnectionError) as error:
                # Do not log signed redirect URLs or exception internals.
                raise RetryableFetch(f"{name}: transport failed ({type(error).__name__})") from None
            try:
                if reply.status != 200 or reply.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise BuildError(f"{name}: unexpected encoding or status")
                length = reply.headers.get("Content-Length")
                if length is not None and (not length.isdecimal() or int(length) != expected):
                    raise BuildError(f"{name}: upstream Content-Length differs from pin")
                return reply
            except BaseException:
                reply.close()
                raise
        raise BuildError(f"{name}: redirect limit exceeded")

    def fetching(self, name, size, operation):
        for attempt in range(self.attempts):
            self.budget.check()
            try:
                with self.open(name, size) as stream:
                    return operation(stream)
            except RetryableFetch:
                if attempt + 1 == self.attempts:
                    raise
                print(f"Retrying {name} ({attempt + 2}/{self.attempts})", file=sys.stderr, flush=True)
                self.budget.backoff(attempt)


def chunk(stream, max_size: int, budget: Budget, name: str) -> bytes:
    budget.check()
    try:
        # read1 won't accumulate many slow network reads to satisfy a large request.
        return stream.read1(max_size) if hasattr(stream, "read1") else stream.read(max_size)
    except (TimeoutError, ConnectionError, http.client.HTTPException):
        raise RetryableFetch(f"{name}: interrupted response stream") from None


def transfer(stream, length, writer, sha, budget, name):
    while length:
        data = chunk(stream, min(length, CHUNK), budget, name)
        if not data:
            raise RetryableFetch(f"{name}: truncated response")
        sha.update(data)
        writer(data)
        length -= len(data)


def check_tail(stream, sha, expected_sha, budget, name):
    if chunk(stream, 1, budget, name):
        raise BuildError(f"{name}: trailing bytes after pinned length")
    if sha.hexdigest() != expected_sha:
        raise BuildError(f"{name}: SHA-256 mismatch")


def fetch_metadata(client, name, size, expected_sha):
    def read(stream):
        body, sha = bytearray(), hashlib.sha256()
        transfer(stream, size, body.extend, sha, client.budget, name)
        check_tail(stream, sha, expected_sha, client.budget, name)
        return bytes(body)
    return client.fetching(name, size, read)


def parse_json(raw, label):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise BuildError(f"{label}: duplicate JSON key")
            result[key] = value
        return result
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise BuildError(f"{label}: invalid JSON") from error


def sha_ok(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def catalog_ok(catalog):
    if not isinstance(catalog, dict) or catalog.get("tag") != TAG or not sha_ok(catalog.get("manifestHash")):
        raise BuildError("catalog: wrong release tag or manifest digest")
    files = catalog.get("files")
    if not isinstance(files, dict) or not 1 <= len(files) <= 25_000 or "menu.html" not in files:
        raise BuildError("catalog: wrong file list")
    seen = set()
    for path, digest in files.items():
        pieces = path.split("/")
        portable = path.lower()
        if (len(path) > 500 or re.search(r"[\\%\x00-\x1f\x7f]", path) or len(pieces) > 24
                or any(not p or p in {".", ".."} or len(p) > 255 for p in pieces)
                or portable in seen or not sha_ok(digest)):
            raise BuildError("catalog: invalid or duplicate file path/digest")
        seen.add(portable)


def manifest_parts(catalog, manifest, expected_parts=EXPECTED_PARTS):
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        raise BuildError("manifest: unsupported version")
    entries = manifest.get("parts")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 999 or len(entries) != expected_parts:
        raise BuildError("manifest: unexpected part count")
    files, end_offsets = catalog["files"], {}
    result, expanded = [], 0
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise BuildError(f"manifest: invalid part {index}")
        size, digest, records = entry.get("size"), entry.get("sha256"), entry.get("records")
        if (type(size) is not int or not 1 <= size <= BLUR_PART_CAP or not sha_ok(digest)
                or not isinstance(records, list) or not 1 <= len(records) <= 25_000):
            raise BuildError(f"manifest: invalid part size, hash or records at {index}")
        part_expanded = 0
        for record in records:
            if not isinstance(record, dict):
                raise BuildError(f"manifest: invalid record in part {index}")
            path, offset, length = record.get("path"), record.get("offset"), record.get("length")
            if (not isinstance(path, str) or path not in files or type(offset) is not int or type(length) is not int
                    or offset != end_offsets.get(path, 0) or (path in end_offsets and offset == 0)
                    or not 0 <= length <= 32 * MIB or offset + length > 1024 * MIB):
                raise BuildError(f"manifest: bad record bounds in part {index}")
            end_offsets[path] = offset + length
            part_expanded += length
        if not 1 <= part_expanded <= 32 * MIB:
            raise BuildError(f"manifest: expanded part size invalid at {index}")
        expanded += part_expanded
        result.append(Part(index, size, digest))
    if len(end_offsets) != len(files) or expanded > 12 * 1024 * MIB:
        raise BuildError("manifest: file table does not match catalog")
    return tuple(result)


def load_plan(client):
    catalog_raw = fetch_metadata(client, "catalog.json", CATALOG_SIZE, CATALOG_SHA)
    catalog = parse_json(catalog_raw, "catalog")
    catalog_ok(catalog)
    manifest_raw = fetch_metadata(client, "manifest.json", MANIFEST_SIZE, catalog["manifestHash"])
    manifest = parse_json(manifest_raw, "manifest")
    return catalog_raw, manifest_raw, manifest_parts(catalog, manifest)


def write_verified_part(client, part: Part, directory: Path) -> tuple[Path, ...]:
    outputs = tuple((directory / name, size) for name, size in part.outputs())

    def write(stream):
        sha = hashlib.sha256()
        created = []
        try:
            for path, size in outputs:
                with path.open("xb") as out:
                    created.append(path)
                    transfer(stream, size, out.write, sha, client.budget, part.name)
                if path.stat().st_size != size or size > CF_FILE_CAP:
                    raise BuildError(f"{path.name}: wrong physical file size")
            check_tail(stream, sha, part.sha256, client.budget, part.name)
            return tuple(created)
        except BaseException:
            # This removes only files exclusively created for the failed attempt.
            for path in created:
                path.unlink(missing_ok=True)
            raise

    return client.fetching(part.name, part.size, write)


def copy_probe(stage):
    probe = ROOT / "probe"
    # Deterministic incompressible test bytes; no binary blob in Git.
    payload = stage / "data-24m.bin"
    digest = hashlib.sha256()
    with payload.open("wb") as target:
        for i in range(24):
            block = hashlib.shake_256(
                b"BLUR synthetic static download probe v2: " + str(i).encode("ascii")
            ).digest(MIB)
            target.write(block)
            digest.update(block)
    if digest.hexdigest() != PROBE_SHA:
        raise BuildError("static probe checksum mismatch")
    for name in ("_headers", "index.html", "probe.js"):
        shutil.copyfile(probe / name, stage / name)


def build(client, output, catalog_raw, manifest_raw, parts, jobs):
    if output.exists() or output.is_symlink():
        raise BuildError(f"refusing to overwrite an existing output {output.name}")
    output.parent.mkdir(parents=True, exist_ok=True)
    required = sum(part.size for part in parts) + SPLIT + len(catalog_raw) + len(manifest_raw) + 384 * MIB
    if shutil.disk_usage(output.parent).free < required:
        raise BuildError(f"not enough free disk for one streamed copy (need {required:,} bytes)")
    with tempfile.TemporaryDirectory(prefix=".blur-static-", dir=output.parent) as tmp:
        stage = Path(tmp) / "dist"
        assets = stage / "game-source" / TAG
        assets.mkdir(parents=True)
        copy_probe(stage)
        (assets.parent / "catalog.json").write_bytes(catalog_raw)
        (assets / "manifest.json").write_bytes(manifest_raw)
        done = length = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(write_verified_part, client, part, assets): part for part in parts}
            try:
                for future in concurrent.futures.as_completed(futures):
                    future.result()
                    done += 1
                    length += futures[future].size
                    if done == 1 or done % 10 == 0 or done == len(parts):
                        print(f"Verified {done}/{len(parts)} logical parts ({length / MIB:.1f} MiB)", flush=True)
            except BaseException:
                client.budget.cancelled.set()
                for future in futures:
                    future.cancel()
                raise
        client.budget.check()
        if output.exists() or output.is_symlink():
            raise BuildError("output appeared during build; no files replaced")
        stage.rename(output)
    print(f"Static assets ready in {output} (not deployed)", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--plan", action="store_true", help="only verify the two metadata blobs and print the size plan")
    action.add_argument("--verify-part", type=int, help="verify metadata and one real logical part, then delete test files")
    parser.add_argument("--jobs", type=int, default=12, help="concurrent downloads (1 to 24, default: 12)")
    parser.add_argument("--deadline-seconds", type=int, default=900, help="fetch/build budget; full Workers Build is capped at 20 minutes")
    parser.add_argument("--output", type=Path, default=ROOT / "dist", help="new output directory (must not already exist)")
    args = parser.parse_args(argv)
    if not 1 <= args.jobs <= 24 or not 10 <= args.deadline_seconds <= 1_140:
        parser.error("jobs or build budget out of range")
    client = GitHub(Budget(args.deadline_seconds))
    try:
        catalog, manifest, parts = load_plan(client)
        physical = sum(len(part.outputs()) for part in parts)
        total = sum(part.size for part in parts)
        print(f"Pinned {TAG}: {len(parts)} logical / {physical} physical, {total:,} bytes, "
              f"{physical - len(parts)} split at {SPLIT:,} bytes", flush=True)
        if args.plan:
            return 0
        if args.verify_part is not None:
            if not 0 <= args.verify_part < len(parts):
                parser.error("part index out of range")
            selected = parts[args.verify_part]
            with tempfile.TemporaryDirectory(prefix="blur-verify-") as temp:
                outputs = write_verified_part(client, selected, Path(temp))
                combined = hashlib.sha256()
                for path in outputs:
                    with path.open("rb") as source:
                        while data := chunk(source, CHUNK, client.budget, path.name):
                            combined.update(data)
                    print(f"{path.name}: {path.stat().st_size:,} bytes", flush=True)
                if combined.hexdigest() != selected.sha256:
                    raise BuildError("physical slices do not reconstruct the manifest hash")
                print(f"{selected.name}: verified exact reconstruction {combined.hexdigest()}", flush=True)
            return 0
        build(client, args.output.absolute(), catalog, manifest, parts, args.jobs)
    except (BuildError, OSError) as error:
        print(f"BLUR build failed: {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
