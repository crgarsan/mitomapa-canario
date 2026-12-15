"""Guard the dependency and workflow boundaries before deployment credentials."""

import base64
import binascii
import copy
import json
import hashlib
import os
from fnmatch import fnmatchcase
from html.parser import HTMLParser
import struct
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path, PurePosixPath
import re
import unittest
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")


def lock_errors(manifest, lock):
    """Check every tarball and every required/optional edge, not just Wrangler."""
    errors = []
    packages = lock.get("packages", {})
    if lock.get("lockfileVersion") != 3 or "" not in packages:
        return ["Missing npm v3 package graph"]
    root = packages[""]
    if root.get("devDependencies") != manifest.get("devDependencies"):
        errors.append("Manifest and lock root dependencies differ")
    version = manifest.get("devDependencies", {}).get("wrangler", "")
    if not EXACT_VERSION.fullmatch(version):
        errors.append("Wrangler must have an exact version")
    if packages.get("node_modules/wrangler", {}).get("version") != version:
        errors.append("Wrangler lock version differs from manifest")

    for name, package in packages.items():
        if name:
            if not EXACT_VERSION.fullmatch(package.get("version", "")):
                errors.append(f"Unpinned package: {name}")
            url = urlsplit(package.get("resolved", ""))
            # This covers npm's installed copies, including aliases and nested
            # dependencies. Bundled code must be checked in the vendor tarballs.
            if (name.rsplit("node_modules/", 1)[-1] == "ws"
                    or package.get("name") == "ws" or url.path.startswith("/ws/-/")):
                ws_version = package.get("version", "")
                match = re.fullmatch(r"8\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", ws_version)
                if (not match or tuple(map(int, match.groups())) < (23, 2)
                        or url.path != f"/ws/-/ws-{ws_version}.tgz"):
                    errors.append(f"Expected a stable ws 8.x >= 8.23.2: {name}")
            if (url.scheme != "https" or url.netloc != "registry.npmjs.org"
                    or not url.path.endswith(".tgz") or url.query or url.fragment):
                errors.append(f"Unexpected package origin: {name}")
            algorithm, _, digest = package.get("integrity", "").partition("-")
            try:
                valid_integrity = algorithm == "sha512" and len(
                    base64.b64decode(digest, validate=True)
                ) == 64
            except (ValueError, binascii.Error):
                valid_integrity = False
            if not valid_integrity:
                errors.append(f"Missing or invalid SHA-512 integrity: {name}")

        # npm resolves a dependency from the package's nearest node_modules
        # directory, then from its ancestors. Optional platform packages must
        # also be retained in the lock even when this runner does not install them.
        dependencies = {
            **package.get("dependencies", {}),
            **package.get("optionalDependencies", {}),
        }
        dependencies.update({
            dependency: version
            for dependency, version in package.get("peerDependencies", {}).items()
            if not package.get("peerDependenciesMeta", {}).get(dependency, {}).get("optional")
        })
        if not name:
            dependencies.update(package.get("devDependencies", {}))
        for dependency in dependencies:
            directory = PurePosixPath(name)
            while True:
                candidate = (directory / "node_modules" / dependency).as_posix()
                if candidate in packages:
                    break
                if directory == PurePosixPath("."):
                    errors.append(f"Missing graph edge: {name} -> {dependency}")
                    break
                directory = directory.parent
    return errors


class DeployPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (ROOT / ".github/workflows/deploy-cloudflare.yml").read_text()
        cls.manifest = json.loads((ROOT / "package.json").read_text())
        cls.lock = json.loads((ROOT / "package-lock.json").read_text())
        cls.steps = re.findall(r"(?ms)^      - (.*?)(?=^      - |\Z)", cls.workflow)

    def test_actions_use_full_commit_ids(self):
        actions = re.findall(r"^\s*- uses: (\S+)(.*)$", self.workflow, re.MULTILINE)
        self.assertEqual(len(actions), 6)
        self.assertEqual({action.split("@")[0] for action, _ in actions},
                         {"actions/checkout", "actions/setup-node", "actions/setup-python"})
        for action, comment in actions:
            with self.subTest(action=action):
                self.assertRegex(action, r"^actions/[a-z-]+@[0-9a-f]{40}$")
                self.assertRegex(comment, r"^\s+# (?:v\d+\.\d+\.\d+|v\d+ \(backport #\d+\))\s*$")

    def test_manifest_and_complete_lock_have_integrity(self):
        self.assertTrue(self.manifest.get("private"))
        self.assertEqual(self.manifest.get("engines", {}).get("node"), ">=22.12.0")
        self.assertEqual(lock_errors(self.manifest, self.lock), [])

    def test_ws_policy_checks_nested_packages_and_aliases(self):
        cases = [
            ("8.21.0", "8.21.0", False),
            ("8.23.0", "8.23.0", False),
            ("8.23.1", "8.23.1", False),
            ("8.23.2-rc.1", "8.23.2-rc.1", False),
            ("8.23.2", "8.23.1", False),
            ("8.23.2", "8.23.2", True),
            ("8.23.10", "8.23.10", True),
            ("8.24.0", "8.24.0", True),
        ]
        for path in ("node_modules/miniflare/node_modules/ws", "node_modules/socket-alias"):
            for version, archive, valid in cases:
                with self.subTest(path=path, version=version, archive=archive):
                    lock = copy.deepcopy(self.lock)
                    lock["packages"][path] = {
                        "version": version,
                        "resolved": f"https://registry.npmjs.org/ws/-/ws-{archive}.tgz",
                        "integrity": "sha512-" + base64.b64encode(bytes(64)).decode(),
                    }
                    if path.endswith("socket-alias"):
                        lock["packages"][path]["name"] = "ws"
                    errors = lock_errors(self.manifest, lock)
                    expected = [] if valid else [f"Expected a stable ws 8.x >= 8.23.2: {path}"]
                    self.assertEqual(errors, expected)

    def test_lock_policy_rejects_tampered_transitive_entries(self):
        dependency = next(iter(self.lock["packages"]["node_modules/wrangler"]["dependencies"]))
        dependency_path = "node_modules/" + dependency
        for mutation in ("integrity", "origin", "missing"):
            with self.subTest(mutation=mutation):
                damaged = copy.deepcopy(self.lock)
                package = damaged["packages"][dependency_path]
                if mutation == "integrity":
                    del package["integrity"]
                elif mutation == "origin":
                    package["resolved"] = "https://example.com/package.tgz"
                else:
                    del damaged["packages"][dependency_path]
                self.assertTrue(lock_errors(self.manifest, damaged))

    def test_install_and_deploy_cannot_fetch_an_unlocked_cli(self):
        self.assertNotRegex(self.workflow, r"\b(?:npx|npm\s+(?:install|i|exec))\b")
        install = next(step for step in self.steps if step.startswith("name: Install Wrangler\n"))
        deploy = next(step for step in self.steps if step.startswith("name: Deploy existing Worker\n"))
        self.assertIn("        run: npm ci --ignore-scripts --no-audit --no-fund\n", install)
        self.assertNotRegex(deploy, r"wrangler\s+(?:deploy|triggers)\b|tools/(?:ensure_https_redirect|check_custom_domain)\.py")
        self.assertLess(self.steps.index(install), self.steps.index(deploy))
        self.assertIn("      WRANGLER_SEND_METRICS: 'false'\n", self.workflow)
        self.assertIn("        run: python3 tools/deploy_cloudflare.py\n", deploy)
        script = (ROOT / "tools/deploy_cloudflare.py").read_text()
        version_id = "147e050b-52e5-4abb-b0a4-8760c96d59f6"
        report = {"type": "version-upload", "version": 1,
                  "worker_name": "mitomapa-canario", "version_id": version_id}
        reports = [
            (json.dumps(report), True),
            (json.dumps({**report, "worker_name": "other-worker"}), False),
            (json.dumps({**report, "version_id": "private-test-marker; env"}), False),
            (json.dumps({**report, "version_id": None}), False),
            (json.dumps({**report, "version": True}), False),
            (json.dumps(report) + "\n" + json.dumps(report), False),
            ("not JSON private-test-marker", False),
        ]
        for payload, valid in reports:
            with self.subTest(report=payload), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                config = json.loads((ROOT / "wrangler.jsonc").read_text())
                config["observability"] = {"enabled": True}
                config["vars"] = {"SHOULD_NOT_LEAK": "private-test-marker"}
                (root / "wrangler.jsonc").write_text(json.dumps(config))
                # Replace only the external CLI; execute the real publication script.
                cli = root / "node_modules" / ".bin" / "wrangler"
                cli.parent.mkdir(parents=True)
                cli.write_text("#!" + sys.executable + "\n" + textwrap.dedent('''\
                    import json, os, sys
                    from pathlib import Path
                    args = sys.argv[1:]
                    root = Path(os.environ["RUNNER_TEMP"])
                    config = json.loads(Path(args[args.index("--config") + 1]).read_text())
                    with (root / "calls.jsonl").open("a") as stream:
                        stream.write(json.dumps({"args": args, "config": config}) + "\\n")
                    if args[:2] == ["versions", "upload"]:
                        Path(os.environ["WRANGLER_OUTPUT_FILE_PATH"]).write_text(os.environ["UPLOAD_REPORT"])
                    '''))
                cli.chmod(0o755)
                result = subprocess.run([sys.executable, "-c", script], cwd=root,
                                        env={"PATH": os.environ["PATH"], "RUNNER_TEMP": temporary,
                                             "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "123",
                                             "GITHUB_RUN_ATTEMPT": "1", "UPLOAD_REPORT": payload,
                                             "CLOUDFLARE_API_TOKEN": "fictitious-token",
                                             "CLOUDFLARE_ACCOUNT_ID": "fictitious-account"},
                                        capture_output=True, text=True)
                calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
                self.assertEqual([call["args"][:2] for call in calls],
                                 [["versions", "upload"], ["versions", "deploy"]] if valid
                                 else [["versions", "upload"]])
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                self.assertNotIn("private-test-marker", result.stdout + result.stderr)
                uploaded = calls[0]
                self.assertIn("--keep-vars", uploaded["args"])
                self.assertIn("--strict", uploaded["args"])
                self.assertEqual(set(uploaded["config"]), {"name", "compatibility_date", "assets", "main"})
                self.assertEqual(uploaded["config"]["main"], str(root / "tools/story-video-ranges.mjs"))
                self.assertEqual(uploaded["config"]["name"], "mitomapa-canario")
                self.assertEqual(uploaded["config"]["compatibility_date"], config["compatibility_date"])
                self.assertEqual(uploaded["config"]["assets"],
                                 {**config["assets"], "directory": str(root / ".deploy")})
                if valid:
                    self.assertEqual(calls[1]["args"][2], version_id + "@100%")
                    self.assertIn("--yes", calls[1]["args"])

    def test_only_story_videos_run_worker_before_assets(self):
        config = json.loads((ROOT / "wrangler.jsonc").read_text())
        self.assertEqual(config["main"], "tools/story-video-ranges.mjs")
        self.assertEqual(config["assets"]["binding"], "ASSETS")
        self.assertEqual(config["assets"]["run_worker_first"], [
            "/media/el-hierro/cuento.mp4",
            "/media/fuerteventura/cuento.mp4",
            "/media/gran-canaria/cuento.mp4",
            "/media/la-gomera/cuento.mp4",
            "/media/la-graciosa/cuento.mp4",
            "/media/la-palma/cuento.mp4",
            "/media/lanzarote/cuento.mp4",
            "/media/tenerife/cuento.mp4",
            "/en/media/el-hierro/story.mp4",
            "/en/media/fuerteventura/story.mp4",
            "/en/media/gran-canaria/story.mp4",
            "/en/media/la-gomera/story.mp4",
            "/en/media/la-graciosa/story.mp4",
            "/en/media/la-palma/story.mp4",
            "/en/media/lanzarote/story.mp4",
            "/en/media/tenerife/story.mp4",
        ])
        self.assertNotIn(config["main"], (ROOT / "SHA256SUMS.txt").read_text())

    def test_checks_run_before_credentials(self):
        deploy_index = next(i for i, step in enumerate(self.steps)
                            if "secrets.CLOUDFLARE_PRODUCTION_API_TOKEN" in step)
        prior_steps = "\n".join(self.steps[:deploy_index])
        self.assertNotIn("secrets.", prior_steps)
        self.assertIn("python3 -m unittest discover -s tests -p 'test_deploy_policy.py'", prior_steps)
        self.assertIn("node --test tests/*.test.js", prior_steps)
        self.assertIn("test_story_formats_browser.py", prior_steps)
        self.assertIn("test_backup_stage.py", prior_steps)
        self.assertIn(".venv/bin/python -m unittest discover -s tests -p 'test_fflate_security.py'", prior_steps)
        self.assertIn("python3 tools/prepare_deploy.py", prior_steps)
        self.assertIn("python3 tools/update_release.py --check", prior_steps)
        self.assertIn("python3 tools/sync_current_elpx.py --check", prior_steps)
        self.assertIn("test_experience_browser.py", prior_steps)
        self.assertEqual(self.workflow.count("secrets."), 2)
        self.assertIn("test_deploy_cloudflare.py", prior_steps)
        self.assertIn("CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_PRODUCTION_API_TOKEN }}", self.steps[deploy_index])
        self.assertIn("CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_PRODUCTION_ACCOUNT_ID }}", self.steps[deploy_index])

    def test_deployment_contracts_remain_restricted(self):
        self.assertIn("  pull_request:\n", self.workflow)
        self.assertIn("  push:\n    branches: [main]\n  workflow_dispatch:\n", self.workflow)
        self.assertIn("    if: github.ref == 'refs/heads/main' && github.repository == 'crgarsan/mitomapa-canario'\n", self.workflow)
        self.assertIn("    environment: production\n", self.workflow)
        permissions = re.search(r"^    permissions:\n((?:      .+\n)+)",
                                self.workflow, re.MULTILINE)
        self.assertIsNotNone(permissions)
        self.assertEqual(permissions.group(1), "      contents: read\n")
        self.assertIn("          persist-credentials: false\n", self.workflow)
        self.assertIn("          node-version: '22'\n", self.workflow)
        self.assertIn("  cancel-in-progress: false\n", self.workflow)
        self.assertIn("  group: mitomapa-cloudflare-${{ github.ref }}\n", self.workflow)

    def test_validation_is_separate_and_cannot_access_production(self):
        validation = self.workflow.split("  validate:\n", 1)[1].split("  deploy:\n", 1)[0]
        deployment = self.workflow.split("  deploy:\n", 1)[1]
        self.assertNotIn("secrets.", validation)
        self.assertNotIn("environment:", validation)
        self.assertIn("    needs: validate\n", deployment)
        self.assertIn("    environment: production\n", deployment)
        self.assertNotIn("pull_request_target", self.workflow)
        self.assertIn("--require-hashes --only-binary=:all:", validation)
        self.assertEqual(self.workflow.count("          python-version: '3.12'"), 2)
        requirements = (ROOT / "requirements-browser-tests.txt").read_text()
        logical = re.sub(r"\\\n\s*", " ", requirements)
        for line in logical.splitlines():
            if line and not line.startswith("#"):
                self.assertRegex(line, r"^[A-Za-z][A-Za-z0-9_-]*==\d+\.\d+\.\d+(?:\s+--hash=sha256:[0-9a-f]{64})+\s*$")

    def test_public_transport_is_required_before_and_after_publication(self):
        before = next(step for step in self.steps if step.startswith("name: Verify public transport before publication\n"))
        after = next(step for step in self.steps if step.startswith("name: Verify public transport after publication\n"))
        deploy = next(step for step in self.steps if step.startswith("name: Deploy existing Worker\n"))
        self.assertLess(self.steps.index(before), self.steps.index(deploy))
        self.assertLess(self.steps.index(deploy), self.steps.index(after))
        for step in (before, after):
            self.assertIn("run: python3 tools/check_public_transport.py", step)
            self.assertNotIn("secrets.", step)
            self.assertNotIn("env:", step)
        verify_ranges = next(step for step in self.steps
                             if step.startswith("name: Verify public story video ranges after publication\n"))
        self.assertLess(self.steps.index(after), self.steps.index(verify_ranges))
        self.assertIn("run: python3 tools/check_public_video_ranges.py", verify_ranges)
        self.assertNotIn("secrets.", verify_ranges)
        self.assertIn("test_public_transport.py", self.workflow)
        self.assertIn("test_python_lock.py", self.workflow)
        self.assertIn("test_archive_limits.py", self.workflow)
        self.assertIn("test_narration_security.py", self.workflow)

    def test_share_preview_is_versioned_and_matches_the_actual_png(self):
        class MetaTags(HTMLParser):
            def __init__(self):
                super().__init__()
                self.values = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "meta":
                    self.values[attrs.get("property", attrs.get("name"))] = attrs.get("content")
        parser = MetaTags()
        parser.feed((ROOT / "index.html").read_text())
        meta = parser.values
        image = urlsplit(meta["og:image"])
        self.assertEqual(image.scheme, "https")
        self.assertEqual(image.netloc, urlsplit(meta["og:url"]).netloc)
        self.assertRegex(image.path, r"^/og-image-v[0-9]+-[0-9]+-[0-9]+\.png$")
        self.assertEqual(meta["twitter:image"], meta["og:image"])
        self.assertEqual(meta["og:image:secure_url"], meta["og:image"])
        self.assertEqual(meta["og:image:type"], "image/png")
        payload = (ROOT / image.path.lstrip("/")).read_bytes()
        self.assertEqual(payload[:8], b"\x89PNG\r\n\x1a\n")
        dimensions = struct.unpack(">II", payload[16:24])
        self.assertEqual(dimensions, (int(meta["og:image:width"]), int(meta["og:image:height"])))
        self.assertEqual(dimensions, (1200, 630))
        self.assertLess(len(payload), 300 * 1024)
        self.assertEqual(payload, (ROOT / "og-image.png").read_bytes())
        public_entry = hashlib.sha256(payload).hexdigest() + "  " + image.path.lstrip("/")
        self.assertTrue(public_entry in (ROOT / "SHA256SUMS.txt").read_text().splitlines(),
                        "The versioned preview must be in the verified public asset inventory")
        self.assertIn("piezas", meta["og:image:alt"].lower())

    def test_audio_loading_remains_limited_to_the_resource_origin(self):
        headers = (ROOT / "_headers").read_text()
        policy = next(line for line in headers.splitlines() if "Content-Security-Policy:" in line)
        directives = dict(part.strip().split(" ", 1) for part in policy.split(":", 1)[1].split(";") if part.strip())
        self.assertEqual(directives["connect-src"], "'self'")
        self.assertEqual(directives["script-src"], "'self'")
        self.assertEqual(directives["media-src"], "'self' data: blob:")

    def test_current_editable_download_has_one_attachment_header_and_its_native_filename(self):
        version = json.loads((ROOT / "VERSION.json").read_text())
        download = "/" + version["download"]["path"]
        headers = (ROOT / "_headers").read_text()
        rules = re.findall(r"(?m)^(\S[^\n]*)\n((?:[ \t]+[^\n]*\n?)+)", headers)
        exact = [block for route, block in rules if route == download]
        self.assertEqual(len(exact), 1, "The current ELPX needs one exact download rule")
        matching = [block for route, block in rules if fnmatchcase(download, route)]
        values = [(name.strip().lower(), value.strip()) for block in matching
                  for name, _, value in (line.partition(":") for line in block.splitlines())]
        filename = "MitoMapa_canario_" + version["rea_exelearning_version"].replace(".", "_") + ".elpx"
        self.assertEqual([value for name, value in values if name == "content-type"],
                         ["application/octet-stream"])
        self.assertEqual([value for name, value in values if name == "content-disposition"],
                         ['attachment; filename="' + filename + '"'])
        global_blocks = [block for route, block in rules if route == "/*"]
        global_headers = {line.partition(":")[0].strip().lower()
                          for block in global_blocks for line in block.splitlines()}
        for protection in ("content-security-policy", "permissions-policy", "referrer-policy",
                           "x-content-type-options", "x-frame-options", "cross-origin-resource-policy"):
            with self.subTest(protection=protection):
                self.assertIn(protection, global_headers)


if __name__ == "__main__":
    unittest.main()
