from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class RuntimeDoctorTests(unittest.TestCase):
    def _components(self):
        from app.runtime_doctor import collect_runtime_doctor
        from app.runtime_paths import resolve_runtime_paths
        from app.runtime_settings import resolve_runtime_settings

        return collect_runtime_doctor, resolve_runtime_paths, resolve_runtime_settings

    def test_default_report_is_safe_and_optional_components_do_not_block_review(self):
        collect, resolve_paths, resolve_settings = self._components()
        with tempfile.TemporaryDirectory() as directory:
            paths = resolve_paths({}, source_root=Path(directory) / "workbench")
            settings = resolve_settings({}, paths=paths)
            report = collect(
                paths,
                settings,
                which=lambda _name: None,
                module_available=lambda _name: False,
            )

        self.assertEqual(report["data_root"]["status"], "ready")
        self.assertEqual(report["ffmpeg"]["status"], "unavailable")
        self.assertEqual(report["whisper"]["status"], "optional_unavailable")
        self.assertEqual(report["hyperframes"]["status"], "optional_unavailable")
        self.assertEqual(report["jianying"]["status"], "optional_unavailable")
        self.assertEqual(report["publisher"]["status"], "disabled")
        self.assertEqual(report["digital_human"]["status"], "disabled")
        self.assertFalse(paths.data_root.exists())

        rendered = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(str(paths.data_root), rendered)
        self.assertNotIn(str(Path.home()), rendered)
        self.assertNotIn("[REDACTED_SECRET]", rendered)
        self.assertNotIn("cookie", rendered.lower())

    def test_explicit_local_adapters_report_available_without_remote_calls(self):
        collect, resolve_paths, resolve_settings = self._components()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_root = root / "workbench"
            binaries = root / "bin"
            runtime = root / "hyperframes"
            jianying = root / "jianying"
            sau_root = root / "publisher"
            paths_to_create = (
                binaries / "ffmpeg",
                binaries / "ffprobe",
                binaries / "node",
                runtime / "node_modules" / ".bin" / "hyperframes",
                runtime / "node_modules" / "gsap" / "dist" / "gsap.min.js",
                jianying / "SKILL.md",
                sau_root / ".venv" / "bin" / "sau",
            )
            for path in paths_to_create:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
                path.chmod(path.stat().st_mode | stat.S_IXUSR)
            paths = resolve_paths({}, source_root=source_root)
            settings = resolve_settings(
                {
                    "MANGO_ENABLE_PUBLISH": "true",
                    "MANGO_SAU_ROOT": str(sau_root),
                    "MANGO_FFMPEG": str(binaries / "ffmpeg"),
                    "MANGO_HYPERFRAMES_RUNTIME_DIR": str(runtime),
                    "MANGO_HYPERFRAMES_BIN": str(
                        runtime / "node_modules" / ".bin" / "hyperframes"
                    ),
                    "MANGO_JY_SKILL_ROOT": str(jianying),
                },
                paths=paths,
            )
            report = collect(
                paths,
                settings,
                which=lambda name: str(binaries / name)
                if (binaries / name).is_file()
                else None,
                module_available=lambda name: name == "whisper",
            )

        self.assertEqual(report["ffmpeg"]["status"], "available")
        self.assertEqual(report["whisper"]["status"], "available")
        self.assertEqual(report["hyperframes"]["status"], "available")
        self.assertEqual(report["jianying"]["status"], "available")
        self.assertEqual(report["publisher"]["status"], "available")

    def test_api_exposes_the_safe_doctor_contract(self):
        from fastapi.testclient import TestClient

        from app.main import app

        response = TestClient(app).get("/api/doctor")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("data_root", payload)
        self.assertIn("hyperframes", payload)
        self.assertIn("publisher", payload)

    def test_cli_returns_json_without_treating_missing_optional_tools_as_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            environment = {
                **os.environ,
                "MANGO_DATA_ROOT": str(Path(directory) / "data"),
                "MANGO_CONFIG_ROOT": str(Path(directory) / "config"),
                "MANGO_ENABLE_PUBLISH": "false",
            }
            completed = subprocess.run(
                [sys.executable, "scripts/run_doctor.py", "--json"],
                cwd=ROOT,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report["publisher"]["status"], "disabled")
