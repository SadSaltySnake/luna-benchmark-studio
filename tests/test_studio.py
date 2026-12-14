"""Unit tests and Power-of-10 static checks for Benchmark Studio."""
import ast
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import zipfile
import unittest
import urllib.error
import warnings
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bench_core as core


def import_bundled_kit(temp_root):
    with mock.patch.object(core, "DATA", temp_root):
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*is_reserved.*", category=DeprecationWarning)
            return core.import_kit(core.BUNDLE, "Bundled")


class FakeResponse:
    def __init__(self, payload_bytes):
        self._stream = io.BytesIO(payload_bytes)

    def read(self, amt=-1):
        return self._stream.read(amt)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class StudioTests(unittest.TestCase):
    def test_is_activity_review_url(self):
        self.assertTrue(core.is_activity_review_url("https://activity.wtf/review"))
        self.assertTrue(core.is_activity_review_url("https://activity.wtf/review/"))
        self.assertTrue(core.is_activity_review_url("http://activity.wtf/review"))
        self.assertTrue(core.is_activity_review_url("activity.wtf/review"))
        self.assertFalse(core.is_activity_review_url("https://activity.wtf/builds"))
        self.assertFalse(core.is_activity_review_url("https://github.com/user/repo"))
        self.assertFalse(core.is_activity_review_url(""))

    def test_fetch_activity_review_parses_and_filters_unsafe(self):
        sample = {
            "syncedAt": "2026-12-13T01:44:15Z",
            "repos": [
                {"owner": "good-owner", "repo": "good.repo_1", "position": 1, "openedAt": "2026-12-10T01:00:00Z"},
                {"owner": "../evil", "repo": "repo", "position": 2},
                {"owner": "owner", "repo": "..", "position": 3},
                {"owner": "owner/sub", "repo": "repo", "position": 4},
            ],
        }
        raw = json.dumps(sample).encode("utf-8")
        builds_raw = json.dumps({"builds": [{"repoUrl": "https://github.com/good-owner/good.repo_1", "vendors": ["amd"]}]}).encode("utf-8")

        def fake_open(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            return FakeResponse(builds_raw if "api/builds" in url else raw)

        with mock.patch("urllib.request.urlopen", side_effect=fake_open):
            result = core.fetch_activity_review(api_url=core.ACTIVITY_REVIEW_API)
        self.assertEqual(result["synced_at"], "2026-12-13T01:44:15Z")
        self.assertEqual(len(result["repos"]), 1)
        self.assertEqual(result["repos"][0]["name"], "good-owner/good.repo_1")
        self.assertEqual(result["repos"][0]["url"], "https://github.com/good-owner/good.repo_1")
        self.assertEqual(result["repos"][0]["gpu"], "AMD")

    def test_fetch_activity_review_rejects_oversized_payload(self):
        oversized = b"x" * (core.MAX_REVIEW_BYTES + 10)
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(oversized)):
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                core.fetch_activity_review(api_url=core.ACTIVITY_REVIEW_API)

    def test_activity_sha_manifest_from_bundled_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = import_bundled_kit(Path(tmp))
            manifest = core.activity_sha_manifest(Path(project["root"]))
            self.assertEqual(len(manifest["runtime_files"]), 13)
            self.assertEqual(len(manifest["archives"]), 3)
            self.assertEqual(len(manifest["presentmon"]), 64)
            self.assertIn("SDL3.dll", manifest["runtime_files"])

    def test_add_catalog_source_and_sha_pinning(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = import_bundled_kit(Path(tmp))
            valid_sha = "a" * 64
            with self.assertRaises(ValueError):
                core.add_catalog_source(project, "https://activity.wtf/review")
            with self.assertRaises(ValueError):
                core.add_catalog_source(project, "https://github.com/test/demo", expected_sha="badsha")
            slug = core.add_catalog_source(
                project, "https://github.com/test-org/demo-build", ref="v1.2.3",
                display_name="Demo Build", expected_sha=valid_sha,
            )
            self.assertEqual(project["expected_sha256"][f"build:{slug}"], valid_sha.upper())
            again = core.add_catalog_source(project, "https://github.com/test-org/demo-build.git", ref="v1.2.3")
            self.assertEqual(slug, again)

    def test_file_sha256_record_and_verify_project_shas(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            project = import_bundled_kit(temp_root)
            kit_root = Path(project["root"])
            work = temp_root / "work"
            work.mkdir()
            project["build_dir"] = str(work)

            # Set up PresentMon and one runtime DLL matching official manifest hashes
            manifest = core.activity_sha_manifest(kit_root)
            tools = kit_root / "tools"
            tools.mkdir(exist_ok=True)
            pm = tools / "PresentMon.exe"
            pm.write_bytes(b"fake-presentmon")
            pm_sha = hashlib.sha256(b"fake-presentmon").hexdigest().upper()
            project.setdefault("expected_sha256", {})["presentmon"] = pm_sha

            # Add an installed build and verify record_build_sha + tampering detection
            slug = core.add_catalog_source(project, "https://github.com/test-org/sample-port", ref="v1.0")
            run_dir = work / f"{slug}-run"
            run_dir.mkdir(parents=True)
            exe = run_dir / "sample.exe"
            exe.write_bytes(b"compiled-binary-v1")
            exe_sha = hashlib.sha256(b"compiled-binary-v1").hexdigest().upper()

            build_info_dir = work / "build-info"
            build_info_dir.mkdir(parents=True)
            core.write_json(build_info_dir / f"{slug}.json", {
                "name": slug, "ready": True, "runExe": "sample.exe", "commit": "1" * 40,
            })
            # Mismatch expected SHA raises
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                core.record_build_sha(work, slug, "f" * 64)
            recorded = core.record_build_sha(work, slug, exe_sha)
            self.assertEqual(recorded, exe_sha)

            # Game executable unpinned -> unpinned status
            game_exe = temp_root / "game.exe"
            game_exe.write_bytes(b"game-data")
            project["game"] = str(game_exe)

            checks = core.verify_project_shas(project, slugs=[slug])
            by_key = {item["key"]: item for item in checks}
            self.assertEqual(by_key["presentmon"]["status"], "verified")
            self.assertEqual(by_key[f"build:{slug}"]["status"], "verified")
            self.assertEqual(by_key["game"]["status"], "unpinned")
            self.assertEqual(by_key["runtime:SDL3.dll"]["status"], "missing")

            # Tamper with build exe (without pinned expected_sha256 -> "modified")
            exe.write_bytes(b"tampered-binary")
            checks_after = core.verify_project_shas(project, slugs=[slug])
            by_key_after = {item["key"]: item for item in checks_after}
            self.assertEqual(by_key_after[f"build:{slug}"]["status"], "modified")

            # Tamper with PresentMon (with pinned expected_sha256 -> "mismatch")
            pm.write_bytes(b"tampered-pm")
            checks_pm = core.verify_project_shas(project, slugs=[slug])
            by_key_pm = {item["key"]: item for item in checks_pm}
            self.assertEqual(by_key_pm["presentmon"]["status"], "mismatch")

            # Check copied runtime DLL tampering detection inside build run dir
            sdl_copy = run_dir / "SDL3.dll"
            sdl_copy.write_bytes(b"wrong-sdl")
            checks_dll = core.verify_project_shas(project, slugs=[slug])
            by_key_dll = {item["key"]: item for item in checks_dll}
            self.assertEqual(by_key_dll[f"build_dll:{slug}:SDL3.dll"]["status"], "mismatch")

            # Check VirusTotal URL helper
            self.assertEqual(
                core.virustotal_hash_url(exe_sha),
                f"https://www.virustotal.com/gui/file/{exe_sha.lower()}",
            )
            self.assertEqual(manifest["presentmon"], manifest["presentmon"].upper())

    def test_scan_malware_defender_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "test.exe"
            sample.write_bytes(b"MZ")
            fake_def = Path(tmp) / "MpCmdRun.exe"

            with mock.patch.object(core, "find_defender", return_value=None):
                res = core.scan_malware_defender(sample)
                self.assertEqual(res["status"], "unavailable")

            with mock.patch.object(core, "find_defender", return_value=fake_def):
                missing_res = core.scan_malware_defender(Path(tmp) / "nope.exe")
                self.assertEqual(missing_res["status"], "error")

                clean_proc = subprocess.CompletedProcess([], 0, stdout="Scan finished.\nfound no threats.", stderr="")
                with mock.patch("subprocess.run", return_value=clean_proc):
                    self.assertEqual(core.scan_malware_defender(sample)["status"], "clean")

                threat_proc = subprocess.CompletedProcess([], 2, stdout="CmdTool: found 1 threat(s)", stderr="")
                with mock.patch("subprocess.run", return_value=threat_proc):
                    self.assertEqual(core.scan_malware_defender(sample)["status"], "threat")

                err_proc = subprocess.CompletedProcess([], 2, stdout="Access denied", stderr="")
                with mock.patch("subprocess.run", return_value=err_proc):
                    self.assertEqual(core.scan_malware_defender(sample)["status"], "error")

    def test_gpu_detection_inference_and_filtering(self):
        self.assertEqual(core.detect_gpu_vendors("AMD Radeon RX 7900 XTX"), ["AMD"])
        self.assertEqual(core.detect_gpu_vendors("NVIDIA GeForce RTX 4070"), ["NVIDIA"])
        self.assertEqual(core.detect_gpu_vendors("Intel Arc A770, AMD Radeon"), ["Intel", "AMD"])
        self.assertEqual(core.detect_gpu_vendors(""), [])
        # CPU graphics never outrank a discrete card, and virtual adapters are ignored.
        self.assertEqual(core.detect_gpu_vendors("AMD Radeon(TM) Graphics, NVIDIA GeForce RTX 4070"), ["NVIDIA", "AMD"])
        self.assertEqual(core.detect_gpu_vendors("Intel(R) UHD Graphics, AMD Radeon RX 7900 XTX"), ["AMD", "Intel"])
        self.assertEqual(core.detect_gpu_vendors("Microsoft Basic Display Adapter, AMD Radeon RX 6800"), ["AMD"])
        self.assertEqual(core.detect_gpu_vendors("Intel(R) UHD Graphics, AMD Radeon"), ["AMD", "Intel"])
        self.assertTrue(core.is_virtual_gpu_adapter("Microsoft Basic Display Adapter"))
        self.assertFalse(core.is_virtual_gpu_adapter("NVIDIA GeForce RTX 4070"))

        # CPU names, cross-vendor upscalers and legal boilerplate are not GPU support.
        self.assertEqual(core.infer_gpu_support("Tested on a Ryzen 7 7800X3D and AMD Ryzen 9 9950X3D."), "?")
        self.assertEqual(core.infer_gpu_support("Runs on Intel Core i7-13700K and Intel Xeon."), "?")
        self.assertEqual(core.infer_gpu_support("System requirements: AMD CPU, 16 GB RAM"), "?")
        self.assertEqual(core.infer_gpu_support("Built with an AMD processor in mind"), "?")
        self.assertEqual(core.infer_gpu_support("x86_64 build, tested on an AMD machine with an NVIDIA GPU"), "NVIDIA")
        self.assertEqual(core.infer_gpu_support("Intel Core i7 tested on NVIDIA hardware"), "NVIDIA")
        self.assertEqual(core.infer_gpu_support("Optimized for RDNA 2 architecture"), "?")
        self.assertEqual(core.infer_gpu_support("NVIDIA, GeForce and DLSS are trademarks of NVIDIA Corporation."), "?")
        self.assertEqual(core.infer_gpu_support("amd-ryzen-tweaks"), "?")
        self.assertEqual(core.infer_gpu_support("NVIDIA GeForce RTX 4070 with AMD FSR 3 and Intel XeSS upscaling"), "NVIDIA")
        self.assertEqual(core.infer_gpu_support("Not affiliated with NVIDIA, AMD or Microsoft."), "?")
        self.assertEqual(core.infer_gpu_support("Tested only on AMD Radeon RX 7600."), "AMD")
        self.assertEqual(core.infer_gpu_support("Intel Arc A770 support"), "Intel")
        self.assertEqual(core.infer_gpu_support("Works on Intel Arc GPUs"), "Intel")
        self.assertEqual(core.infer_gpu_support("Quadro P4000 workstation support"), "NVIDIA")

        self.assertEqual(core.infer_gpu_support("iceboerg00/larp-amd"), "AMD")
        self.assertEqual(core.infer_gpu_support("Supports NVIDIA RTX 4070 and AMD Radeon FSR"), "NVIDIA, AMD")
        self.assertEqual(core.infer_gpu_support("NVIDIA-only port with DLSS"), "NVIDIA")
        self.assertEqual(core.infer_gpu_support("AMD-only port for Radeon"), "AMD")
        self.assertEqual(core.infer_gpu_support("generic gta6 port"), "?")

        self.assertTrue(core.gpu_matches_filter("NVIDIA, AMD", "AMD"))
        self.assertFalse(core.gpu_matches_filter("NVIDIA", "AMD"))
        self.assertFalse(core.gpu_matches_filter("?", "AMD", include_unknown=False))
        self.assertTrue(core.gpu_matches_filter("?", "AMD", include_unknown=True))
        self.assertTrue(core.gpu_matches_filter("NVIDIA", "All"))
        self.assertTrue(core.gpu_matches_filter("Intel", "Intel"))
        self.assertFalse(core.gpu_matches_filter("Intel", "AMD"))

    def test_review_api_is_generic_and_404_is_unavailable(self):
        body = json.dumps({"repos": [{"url": "https://github.com/some-org/some-port.git"},
                                     {"owner": "a", "repo": "b"}, {"url": "https://evil.example/x/y"},
                                     "plain-org/plain-port",
                                     {"repoUrl": "https://github.com/url-org/url-port"}]}).encode()
        seen = []

        def fake_open(req, timeout=10):
            seen.append(req.full_url)
            return FakeResponse(body)

        with mock.patch("urllib.request.urlopen", side_effect=fake_open):
            result = core.fetch_activity_review(api_url="https://example.org/list.json")
        self.assertEqual(seen, ["https://example.org/list.json"])  # no activity.wtf calls for other APIs
        self.assertEqual([r["name"] for r in result["repos"]],
                         ["some-org/some-port", "a/b", "plain-org/plain-port", "url-org/url-port"])
        self.assertEqual(core.validate_review_api_url(" https://example.org/list.json "),
                         "https://example.org/list.json")
        with self.assertRaises(ValueError):
            core.fetch_activity_review(api_url="http://example.org/list.json")
        with self.assertRaises(ValueError):
            core.validate_review_api_url("")
        # No API is used by default: omitting the URL must not fetch anything.
        with mock.patch("urllib.request.urlopen") as opener:
            with self.assertRaises(ValueError):
                core.fetch_activity_review()
            opener.assert_not_called()
        # Pasting the activity.wtf page link (explicitly) normalises to its API URL.
        self.assertEqual(core.validate_review_api_url("https://activity.wtf/review"),
                         core.ACTIVITY_REVIEW_API)
        self.assertEqual(core.validate_review_api_url("activity.wtf/review"),
                         core.ACTIVITY_REVIEW_API)
        seen.clear()
        with mock.patch("urllib.request.urlopen", side_effect=fake_open):
            core.fetch_activity_review(api_url="https://activity.wtf/review")
        self.assertEqual(seen[0], core.ACTIVITY_REVIEW_API)

        missing = urllib.error.HTTPError("u", 404, "nf", None, None)
        with mock.patch("urllib.request.urlopen", side_effect=missing):
            self.assertEqual(core.probe_github_readme_gpu("gone", "repo"), "Unavailable")
        self.assertFalse(core.gpu_matches_filter("Unavailable", "AMD", include_unknown=True))

    def test_probe_readme_and_catalog_gpu_updates(self):
        with self.assertRaises(ValueError):
            core.probe_github_readme_gpu("../bad", "repo")
        readme_bytes = b"# My Port\nTested on AMD Radeon RX 6800 XT."
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(readme_bytes)):
            self.assertEqual(core.probe_github_readme_gpu("user", "port"), "AMD")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertEqual(core.probe_github_readme_gpu("user", "larp-amd"), "AMD")

        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            project = import_bundled_kit(temp_root)
            slug = core.add_catalog_source(
                project, "https://github.com/test-org/amd-port", display_name="AMD Port", gpu="?",
            )
            self.assertTrue(core.update_catalog_gpu(Path(project["root"]), slug, "AMD"))
            rows = {r[0]: r for r in core.catalog(Path(project["root"]))}
            self.assertEqual(rows[slug][4], "AMD")
            work = temp_root / "work"
            src = work / f"{slug}-src"
            src.mkdir(parents=True)
            (src / "README.md").write_text("Runs on AMD Radeon and NVIDIA RTX", encoding="utf-8")
            self.assertEqual(core.detect_local_source_gpu(work, slug), "NVIDIA, AMD")

    def test_batch_catalog_rows_for_added_review_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = import_bundled_kit(Path(tmp))
            root = Path(project["root"])
            first = core.add_catalog_source(
                project, "https://github.com/test-org/one-port", display_name="One Port", gpu="AMD",
            )
            second = core.add_catalog_source(
                project, "https://github.com/test-org/two-port", display_name="Two Port", gpu="NVIDIA",
            )
            rows = core.batch_catalog_rows(root, [second, first, second, "missing-slug", ""])
            self.assertEqual([row[0] for row in rows], [second, first])
            self.assertEqual(rows[0][4], "NVIDIA")
            self.assertEqual(core.batch_catalog_rows(root, []), [])
            self.assertEqual(core.batch_catalog_rows(root, None), [])

    def test_p10_static_compliance_on_new_functions(self):
        core_targets = {
            "is_activity_review_url", "fetch_activity_review", "normalize_sha256",
            "file_sha256", "virustotal_hash_url", "activity_sha_manifest",
            "add_catalog_source", "add_source", "build_executable",
            "record_build_sha", "_sha_record", "_check_file_sha",
            "_check_presentmon_shas", "_check_runtime_shas", "_check_git_commit_sha",
            "_check_build_runtime_dlls", "_check_build_shas", "verify_project_shas",
            "find_defender", "_classify_defender_result", "scan_malware_defender",
            "detect_gpu_vendors", "infer_gpu_support", "gpu_matches_filter",
            "fetch_activity_builds_vendors", "probe_github_readme_gpu", "_parse_review_repo",
            "update_catalog_gpu", "detect_local_source_gpu", "validate_review_api_url",
            "batch_catalog_rows",
        }
        core_tree = ast.parse(core.read_text(ROOT / "bench_core.py"))
        checked = set()
        for node in ast.walk(core_tree):
            if isinstance(node, ast.FunctionDef) and node.name in core_targets:
                checked.add(node.name)
                lines = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(lines, 60, f"bench_core.{node.name} has {lines} lines (>60)")
                for sub in ast.walk(node):
                    self.assertNotIsInstance(sub, ast.While, f"Unbounded while loop in bench_core.{node.name}")
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                        self.assertNotEqual(sub.func.id, node.name, f"Recursion in bench_core.{node.name}")
        self.assertEqual(checked, core_targets)

        studio_targets = {
            "confirm_run_integrity", "detected_gpu_vendor", "gpu_filter_options",
            "parse_gpu_filter", "visible_build_records", "queue_visible_builds",
            "queue_added_builds", "_start_batch_build", "_run_batch_build",
        }
        desk_tree = ast.parse(core.read_text(ROOT / "benchdesk.py"))
        desk_checked = set()
        for node in ast.walk(desk_tree):
            if isinstance(node, ast.ClassDef) and node.name in ("AddSourceDialog", "IntegrityDialog"):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef):
                        desk_checked.add(f"{node.name}.{item.name}")
                        lines = (item.end_lineno or item.lineno) - item.lineno + 1
                        self.assertLessEqual(lines, 60, f"{node.name}.{item.name} has {lines} lines (>60)")
                        for sub in ast.walk(item):
                            self.assertNotIsInstance(sub, ast.While, f"Unbounded while loop in {node.name}.{item.name}")
            elif isinstance(node, ast.FunctionDef) and node.name in studio_targets:
                desk_checked.add(f"Studio.{node.name}")
                lines = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(lines, 60, f"Studio.{node.name} has {lines} lines (>60)")
                for sub in ast.walk(node):
                    self.assertNotIsInstance(sub, ast.While, f"Unbounded while loop in Studio.{node.name}")
        for name in studio_targets:
            self.assertIn(f"Studio.{name}", desk_checked)
        self.assertGreaterEqual(len(desk_checked), 28)

    def test_app_updater_semver_and_sha_parsing(self):
        self.assertEqual(core.parse_semver("0.1.1"), (0, 1, 1, 0))
        self.assertEqual(core.parse_semver("v0.1.2"), (0, 1, 2, 0))
        self.assertLess(core.parse_semver("0.1.1"), core.parse_semver("v0.1.2"))
        self.assertIsNone(core.parse_semver("not-a-version"))
        self.assertEqual(core.parse_semver("0.1.3-beta.1"), (0, 1, 3, 0))
        self.assertLess(core.version_key("0.1.3-beta.1"), core.version_key("0.1.3-beta.2"))
        self.assertLess(core.version_key("0.1.3-beta.2"), core.version_key("0.1.3"))
        self.assertLess(core.version_key("0.1.2"), core.version_key("0.1.3-beta.1"))
        self.assertIs(core.is_prerelease_version("0.1.3-beta.1"), True)
        self.assertIs(core.is_prerelease_version("0.1.3"), False)
        self.assertIs(core.is_prerelease_version("not-a-version"), False)

        sha = "a" * 64
        parsed = core.parse_sha256sums(f"{sha}  Benchmark-Studio-0.1.2-win-x64.exe\n")
        self.assertEqual(parsed["Benchmark-Studio-0.1.2-win-x64.exe"], sha)

    def test_app_updater_check_download_and_verify(self):
        payload = b"fake-binary-payload-for-test"
        expected_sha = hashlib.sha256(payload).hexdigest()
        asset = core._platform_release_asset("0.9.9")
        sums_body = f"{expected_sha}  {asset}\n".encode("utf-8")

        class FakeResp:
            def __init__(self, url, data=b""):
                self._url = url
                self._data = data
                self._pos = 0
                self.headers = {"Content-Length": str(len(data))}

            def geturl(self):
                return self._url

            def read(self, n=-1):
                if n < 0:
                    chunk, self._pos = self._data[self._pos:], len(self._data)
                    return chunk
                chunk = self._data[self._pos:self._pos + n]
                self._pos += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=12):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url.endswith("/releases/latest"):
                return FakeResp("https://github.com/ScikuVRC/luna-benchmark-studio/releases/tag/v0.9.9")
            if url.endswith("/SHA256SUMS.txt"):
                return FakeResp(url, sums_body)
            return FakeResp(url, payload)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                info = core.check_app_update(current_version="0.1.1")
                self.assertIsNotNone(info)
                self.assertEqual(info["version"], "0.9.9")
                self.assertEqual(info["sha256"], expected_sha)
                # Same version with matching SHA -> up to date
                self.assertIsNone(core.check_app_update(current_version="0.9.9", local_sha=expected_sha))
                # Same version with different SHA -> detects hotfix push!
                hotfix = core.check_app_update(current_version="0.9.9", local_sha="1" * 64)
                self.assertIsNotNone(hotfix)
                self.assertTrue(hotfix["hotfix"])
                self.assertIn("new fix", hotfix["version"])
                # Beta newer than latest stable -> no downgrade offer
                self.assertIsNone(core.check_app_update(current_version="0.9.10-beta.1"))
                # Beta of the same version graduates to stable via normal offer, never hotfix
                grad = core.check_app_update(current_version="0.9.9-beta.1", local_sha="1" * 64)
                self.assertIsNotNone(grad)
                self.assertFalse(grad["hotfix"])
                self.assertEqual(grad["version"], "0.9.9")

                downloaded = core.download_app_update(info, dest_dir=Path(tmp))
                self.assertEqual(downloaded.read_bytes(), payload)

                bad_info = {**info, "sha256": "0" * 64}
                downloaded.unlink()
                with self.assertRaises(RuntimeError):
                    core.download_app_update(bad_info, dest_dir=Path(tmp))

    def test_app_update_channel_prerelease(self):
        stable_asset = core._platform_release_asset("0.9.9")
        beta_asset = core._platform_release_asset("0.9.10-beta.1")
        beta_url = f"https://example.test/{beta_asset}"
        stable_url = f"https://example.test/{stable_asset}"
        beta_sha = "a" * 64
        stable_sha = "b" * 64
        releases_body = json.dumps([
            {"tag_name": "v0.9.10-beta.1", "draft": False, "prerelease": True,
             "assets": [{"name": beta_asset, "browser_download_url": beta_url}]},
            {"tag_name": "v0.9.9", "draft": False, "prerelease": False,
             "assets": [{"name": stable_asset, "browser_download_url": stable_url}]},
        ]).encode("utf-8")
        sums_body = f"{beta_sha}  {beta_asset}\n{stable_sha}  {stable_asset}\n".encode("utf-8")

        class FakeResp:
            def __init__(self, url, data=b""):
                self._url = url
                self._data = data
                self._pos = 0
                self.headers = {"Content-Length": str(len(data))}

            def geturl(self):
                return self._url

            def read(self, n=-1):
                if n < 0:
                    chunk, self._pos = self._data[self._pos:], len(self._data)
                    return chunk
                chunk = self._data[self._pos:self._pos + n]
                self._pos += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=12):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.github.com" in url and "/releases" in url and not url.endswith("/SHA256SUMS.txt"):
                return FakeResp(url, releases_body)
            if url.endswith("/SHA256SUMS.txt"):
                return FakeResp(url, sums_body)
            if url.endswith("/releases/latest"):
                return FakeResp("https://github.com/ScikuVRC/luna-benchmark-studio/releases/tag/v0.9.9")
            return FakeResp(url, b"")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            info = core.check_app_update(current_version="0.9.9", channel="prerelease")
            self.assertIsNotNone(info)
            self.assertEqual(info["version"], "0.9.10-beta.1")
            self.assertFalse(info["hotfix"])
            self.assertEqual(info["asset_name"], beta_asset)
            self.assertEqual(info["asset_url"], beta_url)
            self.assertEqual(info["sha256"], beta_sha)
            self.assertIsNone(core.check_app_update(current_version="0.9.10-beta.1", local_sha=beta_sha, channel="prerelease"))
            hot = core.check_app_update(current_version="0.9.10-beta.1", local_sha="1" * 64, channel="prerelease")
            self.assertIsNotNone(hot)
            self.assertTrue(hot["hotfix"])
            self.assertIsNone(core.check_app_update(current_version="0.9.10-beta.2", channel="prerelease"))
            grad = core.check_app_update(current_version="0.9.9-beta.1", local_sha="1" * 64)
            self.assertIsNotNone(grad)
            self.assertEqual(grad["version"], "0.9.9")
            self.assertFalse(grad["hotfix"])

    def test_release_link_normalizes_github_subpaths(self):
        self.assertEqual(
            core.source_revision("https://github.com/motherforge/mothercore/releases", "v0.2.3"),
            ("https://github.com/motherforge/mothercore", "v0.2.3"),
        )
        self.assertEqual(
            core.source_revision("https://github.com/motherforge/mothercore/releases/latest", ""),
            ("https://github.com/motherforge/mothercore", ""),
        )
        self.assertEqual(
            core.source_revision("https://github.com/motherforge/mothercore/releases/tag/v0.2.3", ""),
            ("https://github.com/motherforge/mothercore", "v0.2.3"),
        )
        self.assertEqual(
            core.source_revision("https://github.com/motherforge/mothercore/tree/main", ""),
            ("https://github.com/motherforge/mothercore", "main"),
        )

    def test_start_activity_quotes_spaced_path_for_elevated_start_process(self):
        with tempfile.TemporaryDirectory(prefix="Benchmark Studio ") as tmp:
            root = Path(tmp)
            with mock.patch("subprocess.Popen") as popen_mock:
                core.start_activity(root, "", "mothercore", elevated=True, fresh=False)
                popen_mock.assert_called_once()
                cmd = popen_mock.call_args[0][0]
                broker = cmd[-1]
                launcher = root / "scripts" / ".luna-run.ps1"
                self.assertIn(f"'\"{launcher}\"'", broker)

    def test_activity_pass_repair_quotes_nested_launcher_and_reports_failure(self):
        with tempfile.TemporaryDirectory(prefix="Benchmark Studio ") as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            path = scripts / "bench.ps1"
            with zipfile.ZipFile(core.BUNDLE) as bundle:
                path.write_bytes(bundle.read("activity-bench-kit/scripts/bench.ps1"))
            core.repair_activity_pass_launcher(root)
            fixed = core.read_text(path)
            self.assertIn(r"""'-File', "`"$Play`"" """.rstrip(), fixed)
            self.assertIn("$launcher.HasExited -and $launcher.ExitCode -ne 0", fixed)
            self.assertIn("Get-Content -LiteralPath $launchError -Tail 6", fixed)
            core.repair_activity_pass_launcher(root)
            self.assertEqual(core.read_text(path), fixed)

    def test_native_environment_puts_windows_powershell_modules_first(self):
        if not core.WINDOWS:
            self.skipTest("Windows only")
        ps7_path = r"C:\Program Files\PowerShell\7\Modules"
        inbox = r"\WindowsPowerShell\v1.0\Modules"
        # Inherited keys may be upper-case (as pwsh leaves them); the rewrite must still find them.
        with mock.patch.dict(core.os.environ, {"PSMODULEPATH": ps7_path + ";C:\\assistant\\Modules"}, clear=True):
            env = core.native_environment()
        entries = env["PSModulePath"].split(";")
        self.assertTrue(entries[0].endswith(inbox), entries)
        self.assertIn(ps7_path, entries)
        self.assertIn(r"C:\assistant\Modules", entries)
        self.assertNotIn("PSMODULEPATH", env)
        # An explicit override still wins.
        self.assertEqual(core.native_environment({"PSModulePath": "X"})["PSModulePath"], "X")

    def test_studio_setup_download_suppresses_curl_progress_error(self):
        # curl's progress meter on stderr must not terminate PS 5.1 setup (ErrorActionPreference=Stop).
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "setup.ps1"
            with zipfile.ZipFile(core.BUNDLE) as bundle:
                path.write_bytes(bundle.read("activity-bench-kit/scripts/setup.ps1"))
            script = core.studio_setup_script(core.read_text(path))
        self.assertIn("'-fsSL'", script)
        self.assertIn("$ErrorActionPreference = 'Continue'", script)
        self.assertNotIn("'-fSL',", script)

    def test_windows_updater_script_is_plain_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = core._write_windows_updater(Path(tmp) / "new.exe", Path(tmp) / "app.exe", 12345)
            try:
                content = script.read_text(encoding="ascii")
                self.assertIn('set "PID=12345"', content)
                self.assertNotIn("EncodedCommand", content)
                self.assertNotIn("FromBase64String", content)
                self.assertIn(".old-", content)
                self.assertIn("luna-update-", content)
                self.assertIn('ren "%DST%"', content)
            finally:
                script.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
