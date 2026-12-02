#!/usr/bin/env python3
"""Publish the verified public MitoMapa stage to its independent Bunny pilot."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import quote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler
import zipfile

from prepare_backup import file_hash
from release_metadata import native_download_rows


STORAGE = "storage.bunnycdn.com"
ZONE = "mitomapapilotofa96740"
CDN = f"{ZONE}.b-cdn.net"
MAX_NATIVE_BYTES = 500 * 1024 * 1024
MAX_NATIVE_EXPANDED_BYTES = 1024 * 1024 * 1024
MIME = {
    ".elpx": "application/octet-stream",
    ".js": "application/javascript",
    ".m3u8": "application/vnd.apple.mpegurl",
    ".m4s": "video/iso.segment",
    ".mjs": "application/javascript",
    ".vtt": "text/vtt",
    ".wasm": "application/wasm",
}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


class ReleaseRedirect(HTTPRedirectHandler):
    """Follow only verified GitHub release-asset HTTPS redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if (url.scheme != "https" or url.hostname not in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
                or url.username is not None or url.password is not None or url.port not in (None, 443)):
            raise ValueError("Unexpected GitHub release asset redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def stage_native_downloads(stage):
    version = json.loads((stage / "VERSION.json").read_bytes())
    rows = native_download_rows(version)
    if len(rows) != 2 or any(row["bytes"] > MAX_NATIVE_BYTES for row in rows):
        raise ValueError("The stage requires two bounded native ELPX releases")
    directory = stage / "downloads" / "elpx-nativo"
    directory.mkdir(parents=True, exist_ok=True)
    opener = build_opener(ReleaseRedirect())
    for row in rows:
        digest = sha256()
        size = 0
        with tempfile.TemporaryDirectory(dir=directory) as work:
            pending = Path(work) / "release.elpx"
            with opener.open(row["url"], timeout=30) as source, pending.open("wb") as target:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    size += len(block)
                    if size > row["bytes"]:
                        raise ValueError(f"Native ELPX exceeds declared length: {row['filename']}")
                    digest.update(block)
                    target.write(block)
            if size != row["bytes"] or digest.hexdigest() != row["sha256"]:
                raise ValueError(f"Native ELPX does not match VERSION.json: {row['filename']}")
            with zipfile.ZipFile(pending) as archive:
                members = archive.infolist()
                if len(members) > 10_000 or sum(member.file_size for member in members) > MAX_NATIVE_EXPANDED_BYTES:
                    raise ValueError(f"Native ELPX exceeds the expanded archive limit: {row['filename']}")
                if archive.testzip() is not None:
                    raise ValueError(f"Invalid native ELPX CRC: {row['filename']}")
            pending.replace(directory / row["filename"])


def inventory(stage):
    records = {}
    for path in sorted(stage.rglob("*")):
        relative = path.relative_to(stage)
        if relative.parts[0] == "_story_video_parts":
            continue
        if path.is_symlink() or any(part.startswith(".") for part in relative.parts):
            raise ValueError(f"Unexpected path in public stage: {relative}")
        if path.is_dir():
            continue
        if not path.is_file() or relative.as_posix() == "RELEASE.json":
            raise ValueError(f"Unexpected path in public stage: {relative}")
        records[relative.as_posix()] = {"bytes": path.stat().st_size, "sha256": file_hash(path)}
    return records


def release_prefix(commit, records):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Expected the full Git SHA of the staged commit")
    return f"releases/{commit}/{sha256(json_bytes(records)).hexdigest()}/"


def put_file(name, path, checksum, access_key):
    size = path.stat().st_size
    headers = {
        "AccessKey": access_key,
        "Checksum": checksum.upper(),
        "Content-Length": str(size),
        "Content-Type": MIME.get(path.suffix.lower()) or mimetypes.guess_type(name)[0] or "application/octet-stream",
    }
    status = "connection failed"
    for attempt in range(3):
        if attempt:
            time.sleep(2 ** attempt)
        connection = http.client.HTTPSConnection(STORAGE, timeout=90)
        try:
            with path.open("rb") as source:
                connection.request("PUT", f"/{ZONE}/{quote(name, safe='/')}", body=source, headers=headers)
            result = connection.getresponse()
            status = result.status
            if status == 201:
                return
            if status not in {408, 429, 500, 502, 503, 504}:
                break
        except (OSError, http.client.HTTPException) as error:
            status = type(error).__name__
        finally:
            connection.close()
    raise RuntimeError(f"Bunny rejected {name}: {status}")


def verify_public_file(name, details):
    for attempt in range(3):
        if attempt:
            time.sleep(2 ** attempt)
        connection = http.client.HTTPSConnection(CDN, timeout=15)
        try:
            connection.request("HEAD", "/" + quote(name, safe="/"), headers={"Accept-Encoding": "identity"})
            result = connection.getresponse()
            if result.status == 200 and result.getheader("Content-Length") == str(details["bytes"]):
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
    raise RuntimeError(f"Could not verify the public Bunny file: {name}")


def verify_public_files(prefix, records):
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda item: verify_public_file(prefix + item[0], item[1]), records.items()))


def publish(stage, commit, access_key, *, upload_file=put_file, verify_files=verify_public_files):
    if not access_key or not access_key.isascii() or not access_key.isprintable() or access_key.strip() != access_key:
        raise ValueError("BUNNY_STORAGE_ACCESS_KEY must be configured for the pilot environment")
    records = inventory(stage)
    if not {"index.html", "index-en.html", "VERSION.json", "SHA256SUMS.txt"} <= records.keys():
        raise ValueError("The verified bilingual public stage is incomplete")
    prefix = release_prefix(commit, records)

    def upload(item):
        name, info = item
        upload_file(prefix + name, stage / name, info["sha256"], access_key)

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(upload, records.items()))
    verify_files(prefix, records)
    with tempfile.TemporaryDirectory() as work:
        marker = Path(work) / "RELEASE.json"
        payload = json_bytes({"commit": commit, "files": records})
        marker.write_bytes(payload)
        upload_file(prefix + marker.name, marker, sha256(payload).hexdigest(), access_key)
        verify_files(prefix, {marker.name: {"bytes": len(payload)}})
    return f"https://{CDN}/{prefix}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--stage-native", action="store_true")
    parser.add_argument("--commit")
    args = parser.parse_args()
    if args.stage_native:
        stage_native_downloads(args.stage)
    else:
        if not args.commit:
            parser.error("--commit is required to publish")
        url = publish(args.stage, args.commit, os.environ.get("BUNNY_STORAGE_ACCESS_KEY"))
        print(url)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as target:
                target.write(f"Bunny pilot for `{args.commit}`\n\n[Open verified copy]({url})\n")


if __name__ == "__main__":
    main()
