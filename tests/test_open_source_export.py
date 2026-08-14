from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "export-manifest.yml"
EXPORTER = ROOT / "scripts" / "export_open_source.py"
CHECKER = ROOT / "scripts" / "check_public_export.py"


class OpenSourceExportTests(unittest.TestCase):
    def _make_source(self, root: Path) -> None:
        self.assertTrue(
            MANIFEST.is_file(),
            "The public exporter requires a deny-by-default manifest.",
        )
        shutil.copy2(MANIFEST, root / "export-manifest.yml")
        files = {
            "app/core.py": "def run():\n    return 'ok'\n",
            "app/main.py": "def app():\n    return 'ok'\n",
            "app/runtime_doctor.py": "def doctor():\n    return {}\n",
            "app/runtime_paths.py": "def paths():\n    return {}\n",
            "app/runtime_settings.py": "def settings():\n    return {}\n",
            "tests/test_core.py": "def test_ok():\n    assert True\n",
            "config/examples/brand_profile.json": '{"brand":"本地创作者"}\n',
            "samples/synthetic/demo_input.json": '{"synthetic":true}\n',
            "docs/ARCHITECTURE.md": "# Architecture\n",
            "README.md": "# Local Workbench\n",
            ".env.example": "MANGO_ENABLE_PUBLISH=false\n",
            "Dockerfile": "FROM python:3.11-slim\n",
            "LICENSE": "Apache-2.0\n",
            "docker-compose.yml": "services: {}\n",
            "requirements.lock": "fastapi==0.137.1\n",
            ".gitignore": "data/*\n!data/.gitkeep\n",
            "data/.gitkeep": "",
            "scripts/run_doctor.py": "print('doctor')\n",
            "scripts/run_public_checks.sh": "#!/usr/bin/env bash\n",
            "scripts/verify_ip_memory_acceptance.py": "print('acceptance')\n",
            "scripts/export_open_source.py": EXPORTER.read_text(encoding="utf-8"),
            "scripts/check_public_export.py": CHECKER.read_text(encoding="utf-8"),
            ".github/workflows/ci.yml": "name: test\n",
            ".github/workflows/release-verify.yml": "name: test\n",
            "data/jobs/real-task.json": '{"private":true}\n',
            "data/uploads/source.mp4": "not-exported-media",
            "data/archive.sqlite3": "SQLite format 3\x00",
            ".env": "MANGO_OPENAI_API_" + "KEY=should-not-leave\n",
            "cookies/session.json": "{" + '"cookie"' + ":" + '"private"' + "}\n",
            "node_modules/library/index.js": "module.exports = 1\n",
            "output/final.mp4": "not-exported-media",
        }
        for relative_path, content in files.items():
            path = root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def _export(self, source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(EXPORTER),
                "--source",
                str(source),
                "--destination",
                str(destination),
                "--version",
                "v0.1.0-test",
            ],
            text=True,
            capture_output=True,
            check=False,
        )

    def _check(self, destination: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CHECKER), str(destination), "--json"],
            text=True,
            capture_output=True,
            check=False,
        )

    def test_allowlisted_source_exports_without_runtime_data_or_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)

            result = self._export(source, destination)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((destination / "app" / "core.py").is_file())
            self.assertTrue((destination / "tests" / "test_core.py").is_file())
            self.assertTrue((destination / "config" / "examples" / "brand_profile.json").is_file())
            self.assertTrue((destination / "samples" / "synthetic" / "demo_input.json").is_file())
            self.assertTrue((destination / "docs" / "ARCHITECTURE.md").is_file())
            self.assertFalse((destination / "data" / "jobs").exists())
            self.assertFalse((destination / "cookies").exists())
            self.assertFalse((destination / "node_modules").exists())
            self.assertFalse((destination / ".env").exists())
            self.assertTrue((destination / "export-report.json").is_file())

            checked = self._check(destination)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertTrue(json.loads(checked.stdout)["ok"])

    def test_sensitive_text_in_an_allowlisted_file_blocks_before_destination_is_written(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)
            (source / "app" / "private.py").write_text(
                "ROOT = " + repr("/" + "Users/example/private") + "\n",
                encoding="utf-8",
            )

            result = self._export(source, destination)

            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(destination.exists())

    def test_profile_content_is_reported_separately_from_private_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)
            manifest_path = source / "export-manifest.yml"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            profile_term = "芒果" + "AI"
            manifest["text_scan"]["forbidden_substrings"].append(profile_term)
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (source / "app" / "profile.py").write_text(
                "BRAND = " + repr(profile_term) + "\n", encoding="utf-8"
            )

            result = self._export(source, destination)

        self.assertNotEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        codes = {item["code"] for item in report["errors"]}
        self.assertIn("prohibited_profile_content", codes)
        self.assertNotIn("private_path", codes)

    def test_binary_fixture_requires_explicit_manifest_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)
            fixture = source / "samples" / "synthetic" / "fixture.bin"
            fixture.write_bytes(b"\x00synthetic-binary")

            blocked = self._export(source, destination)
            self.assertNotEqual(blocked.returncode, 0)

            manifest = json.loads((source / "export-manifest.yml").read_text(encoding="utf-8"))
            manifest["approved_synthetic_fixtures"] = {
                "samples/synthetic/fixture.bin": hashlib.sha256(fixture.read_bytes()).hexdigest()
            }
            (source / "export-manifest.yml").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            allowed = self._export(source, destination)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual((destination / "samples" / "synthetic" / "fixture.bin").read_bytes(), fixture.read_bytes())

    def test_independent_scanner_rejects_later_private_path_injection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)
            self.assertEqual(self._export(source, destination).returncode, 0)
            (destination / "app" / "injected.py").write_text(
                "PATH = " + repr("/" + "Users/example/private") + "\n",
                encoding="utf-8",
            )

            checked = self._check(destination)

        self.assertNotEqual(checked.returncode, 0)
        report = json.loads(checked.stdout)
        self.assertFalse(report["ok"])
        self.assertIn("private_path", {item["code"] for item in report["errors"]})

    def test_export_report_summarizes_exclusions_without_disclosing_source_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)
            excluded_name = "config/com." + "mango" + "ai" + ".workbench.plist"
            (source / excluded_name).write_text("private metadata\n", encoding="utf-8")

            result = self._export(source, destination)

            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((destination / "export-report.json").read_text(encoding="utf-8"))
            self.assertIn("excluded_summary", report)
            self.assertNotIn("excluded", report)
            self.assertNotIn(excluded_name, json.dumps(report, ensure_ascii=False))

    def test_checker_can_run_from_export_without_creating_unallowlisted_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "export"
            source.mkdir()
            self._make_source(source)
            self.assertEqual(self._export(source, destination).returncode, 0)

            checked = subprocess.run(
                [
                    sys.executable,
                    str(destination / "scripts" / "check_public_export.py"),
                    str(destination),
                    "--json",
                ],
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertTrue(json.loads(checked.stdout)["ok"])
            self.assertFalse((destination / "scripts" / "__pycache__").exists())


if __name__ == "__main__":
    unittest.main()
