"""Offline contract tests: fictitious files, callbacks, no credentials or network."""

from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import Request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import publish_bunny


COMMIT = "fa96740da564257eeffa7b5e1f8986eef9756541"
EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ABC_SHA = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
EXPECTED = {
    "index.html": {"bytes": 3, "sha256": ABC_SHA},
    "index-en.html": {"bytes": 0, "sha256": EMPTY_SHA},
    "VERSION.json": {"bytes": 2, "sha256": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"},
    "SHA256SUMS.txt": {"bytes": 0, "sha256": EMPTY_SHA},
}


class BunnyPublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.stage = Path(temporary.name) / "stage"
        self.stage.mkdir()
        for name, content in {"index.html": b"abc", "index-en.html": b"",
                              "VERSION.json": b"{}", "SHA256SUMS.txt": b""}.items():
            (self.stage / name).write_bytes(content)
        for target in ("http.client.HTTPSConnection", "urllib.request.OpenerDirector.open"):
            guard = patch(target, side_effect=AssertionError("Network is forbidden in offline tests"))
            guard.start()
            self.addCleanup(guard.stop)

    def test_inventory_preserves_relative_paths_lengths_and_literal_hashes(self):
        self.assertEqual(publish_bunny.inventory(self.stage), EXPECTED)

    def test_inventory_excludes_only_cloudflare_video_parts(self):
        (self.stage / "_story_video_parts/hash").mkdir(parents=True)
        (self.stage / "_story_video_parts/hash/0.bin").write_bytes(b"abc")
        (self.stage / "assets").mkdir()
        (self.stage / "assets/a.bin").write_bytes(b"abc")
        expected = dict(EXPECTED, **{"assets/a.bin": {"bytes": 3, "sha256": ABC_SHA}})
        self.assertEqual(publish_bunny.inventory(self.stage), expected)

    def test_inventory_rejects_symbolic_file_links(self):
        (self.stage / "linked.html").symlink_to(self.stage / "index.html")
        with self.assertRaises(ValueError):
            publish_bunny.inventory(self.stage)

    def test_inventory_rejects_symbolic_directory_links(self):
        real = self.stage.parent / "real"
        real.mkdir()
        (real / "file.bin").write_bytes(b"abc")
        (self.stage / "linked").symlink_to(real, target_is_directory=True)
        with self.assertRaises(ValueError):
            publish_bunny.inventory(self.stage)

    def test_inventory_rejects_a_preexisting_release_marker(self):
        (self.stage / "RELEASE.json").write_text("{}")
        with self.assertRaises(ValueError):
            publish_bunny.inventory(self.stage)

    def test_release_prefix_is_valid_and_independent_of_record_order(self):
        prefix = publish_bunny.release_prefix(COMMIT, EXPECTED)
        self.assertRegex(prefix, rf"^releases/{COMMIT}/[0-9a-f]{{64}}/$")
        reordered = dict(reversed(list(EXPECTED.items())))
        self.assertEqual(prefix, publish_bunny.release_prefix(COMMIT, reordered))

    def test_release_prefix_changes_when_a_file_identity_changes(self):
        changed = {name: dict(details) for name, details in EXPECTED.items()}
        changed["index.html"]["sha256"] = EMPTY_SHA
        self.assertNotEqual(publish_bunny.release_prefix(COMMIT, EXPECTED),
                            publish_bunny.release_prefix(COMMIT, changed))

    def test_release_prefix_rejects_branch_names_or_invalid_commits(self):
        for commit in ("main", COMMIT[:-1], COMMIT + "a", "g" * 40, "../" + COMMIT, COMMIT.upper()):
            with self.subTest(commit=commit), self.assertRaises(ValueError):
                publish_bunny.release_prefix(commit, EXPECTED)

    def test_all_files_are_uploaded_then_verified_before_the_marker(self):
        events = []

        def upload(name, path, checksum, key):
            self.assertIsInstance(path, Path)
            self.assertEqual(checksum, sha256(path.read_bytes()).hexdigest())
            self.assertRegex(checksum, r"^[0-9a-f]{64}$")
            self.assertEqual(key, "fictitious-offline-key")
            events.append(("upload", name))
            if name.endswith("/RELEASE.json"):
                marker = json.loads(path.read_bytes())
                self.assertEqual(marker, {"commit": COMMIT, "files": EXPECTED})

        def verify(prefix, records):
            events.append(("verify", prefix, records))

        url = publish_bunny.publish(self.stage, COMMIT, "fictitious-offline-key",
                                    upload_file=upload, verify_files=verify)
        self.assertEqual(len(events), 7)  # Four files, first verification, marker, final verification.
        first_verify = events[4]
        self.assertEqual(first_verify[0], "verify")
        prefix = first_verify[1]
        self.assertEqual(first_verify[2], EXPECTED)
        self.assertCountEqual([event[1] for event in events[:4]], [prefix + name for name in EXPECTED])
        self.assertTrue(all(event[0] == "upload" for event in events[:4]))
        self.assertEqual(events[5], ("upload", prefix + "RELEASE.json"))
        self.assertEqual(events[6][0], "verify")
        self.assertEqual(set(events[6][2]), {"RELEASE.json"})
        self.assertEqual(urlsplit(url).scheme, "https")
        self.assertEqual(urlsplit(url).path, "/" + prefix)

    def test_a_failed_file_upload_prevents_verification_and_marker(self):
        events = []

        def upload(name, path, checksum, key):
            events.append(("upload", name))
            if name.endswith("/index.html"):
                raise OSError("fictitious offline upload failure")

        def verify(prefix, records):
            events.append(("verify", prefix))

        with self.assertRaises(OSError):
            publish_bunny.publish(self.stage, COMMIT, "fictitious-offline-key",
                                  upload_file=upload, verify_files=verify)
        self.assertTrue(events)
        self.assertTrue(all(event[0] == "upload" and not event[1].endswith("/RELEASE.json") for event in events))

    def test_failed_content_verification_prevents_marker_upload(self):
        events = []

        def upload(name, path, checksum, key):
            events.append(name)

        def verify(prefix, records):
            raise ValueError("fictitious offline verification failure")

        with self.assertRaises(ValueError):
            publish_bunny.publish(self.stage, COMMIT, "fictitious-offline-key",
                                  upload_file=upload, verify_files=verify)
        self.assertEqual(len(events), 4)
        self.assertFalse(any(name.endswith("/RELEASE.json") for name in events))

    def test_failed_marker_verification_does_not_return_a_success_url(self):
        events = []

        def upload(name, path, checksum, key):
            events.append(name)

        def verify(prefix, records):
            if "RELEASE.json" in records:
                raise ValueError("fictitious offline marker failure")

        with self.assertRaises(ValueError):
            publish_bunny.publish(self.stage, COMMIT, "fictitious-offline-key",
                                  upload_file=upload, verify_files=verify)
        self.assertEqual(sum(name.endswith("/RELEASE.json") for name in events), 1)

    def test_missing_key_rejects_before_any_upload(self):
        def forbidden(*args):
            self.fail("No upload or verification may run without a key")

        with self.assertRaises(ValueError):
            publish_bunny.publish(self.stage, COMMIT, "", upload_file=forbidden, verify_files=forbidden)

    def test_incomplete_stage_rejects_before_any_upload(self):
        (self.stage / "index-en.html").unlink()

        def forbidden(*args):
            self.fail("An incomplete bilingual stage must not upload")

        with self.assertRaises(ValueError):
            publish_bunny.publish(self.stage, COMMIT, "fictitious-offline-key",
                                  upload_file=forbidden, verify_files=forbidden)

    def native_fixture(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("content.xml", "<ode>Fictitious classroom resource</ode>")
        payload = buffer.getvalue()
        rows = []
        for language, name in [("es", "MitoMapa_Canario_ES"),
                               ("en-GB", "MitoMapa_Canary_Islands_EN")]:
            filename = name + "_v5_0_1.elpx"
            rows.append({"language": language, "version": "5.0.1", "exelearning_runtime_version": "4.0.6",
                         "filename": filename, "bytes": len(payload), "sha256": sha256(payload).hexdigest(),
                         "url": "https://github.com/crgarsan/mitomapa-canario/releases/download/elpx-v5.0.1/" + filename})
        return payload, rows

    def test_native_downloads_copy_only_the_pinned_bytes_with_valid_crc(self):
        payload, rows = self.native_fixture()
        (self.stage / "VERSION.json").write_text(json.dumps({"native_downloads": rows}))
        allowed = {row["url"] for row in rows}

        class FakeOpener:
            def open(self, url, timeout):
                if url not in allowed:
                    raise AssertionError("Unexpected download URL")
                return io.BytesIO(payload)

        with patch.object(publish_bunny, "build_opener", return_value=FakeOpener()):
            publish_bunny.stage_native_downloads(self.stage)
        for row in rows:
            self.assertEqual((self.stage / "downloads/elpx-nativo" / row["filename"]).read_bytes(), payload)

    def test_native_hash_mismatch_does_not_replace_an_existing_file(self):
        payload, rows = self.native_fixture()
        rows[0]["sha256"] = "0" * 64
        (self.stage / "VERSION.json").write_text(json.dumps({"native_downloads": rows}))
        destination = self.stage / "downloads/elpx-nativo" / rows[0]["filename"]
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"previous fictitious copy")

        class FakeOpener:
            def open(self, url, timeout):
                return io.BytesIO(payload)

        with patch.object(publish_bunny, "build_opener", return_value=FakeOpener()):
            with self.assertRaises(ValueError):
                publish_bunny.stage_native_downloads(self.stage)
        self.assertEqual(destination.read_bytes(), b"previous fictitious copy")
        self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_release_redirect_policy_accepts_only_asset_hosts_over_https(self):
        handler = publish_bunny.ReleaseRedirect()
        request = Request("https://github.com/crgarsan/mitomapa-canario/releases/download/elpx-v5.0.1/resource.elpx")
        accepted = "https://release-assets.githubusercontent.com/resource.elpx"
        redirected = handler.redirect_request(request, None, 302, "Found", {}, accepted)
        self.assertEqual(redirected.full_url, accepted)
        for destination in ["https://example.com/resource.elpx",
                            "http://release-assets.githubusercontent.com/resource.elpx",
                            "https://release-assets.githubusercontent.com:8443/resource.elpx"]:
            with self.subTest(destination=destination), self.assertRaises(ValueError):
                handler.redirect_request(request, None, 302, "Found", {}, destination)


if __name__ == "__main__":
    unittest.main()
