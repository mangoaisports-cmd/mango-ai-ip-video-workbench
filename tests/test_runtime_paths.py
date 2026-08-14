import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class RuntimePathsTests(unittest.TestCase):
    def _module(self):
        module_path = ROOT / "app" / "runtime_paths.py"
        self.assertTrue(
            module_path.is_file(),
            "Runtime paths must be explicit before the public release can run outside the maintainer workstation.",
        )
        from app.runtime_paths import ensure_runtime_directories, resolve_runtime_paths

        return ensure_runtime_directories, resolve_runtime_paths

    def test_default_data_root_is_next_to_source_without_writing(self):
        _ensure, resolve = self._module()
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "workbench"
            paths = resolve({}, source_root=source_root)

            self.assertEqual(paths.source_root, source_root.resolve())
            self.assertEqual(paths.data_root, source_root.resolve() / "data")
            self.assertEqual(paths.config_root, source_root.resolve() / "data" / "config")
            self.assertEqual(paths.foundation_root, source_root.resolve() / "data" / "foundation")
            self.assertEqual(paths.jobs_root, source_root.resolve() / "data" / "jobs")
            self.assertEqual(paths.ip_memory_database, source_root.resolve() / "data" / "ip_memory" / "ip_memory.sqlite3")
            self.assertFalse(paths.data_root.exists())

    def test_relative_environment_roots_are_source_relative(self):
        _ensure, resolve = self._module()
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "workbench"
            paths = resolve(
                {"MANGO_DATA_ROOT": "var/data", "MANGO_CONFIG_ROOT": "var/config"},
                source_root=source_root,
            )

            self.assertEqual(paths.data_root, source_root.resolve() / "var" / "data")
            self.assertEqual(paths.config_root, source_root.resolve() / "var" / "config")
            self.assertEqual(paths.one_click_jobs_root, source_root.resolve() / "var" / "data" / "one_click_jobs")

    def test_directory_creation_is_explicit(self):
        ensure, resolve = self._module()
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "workbench"
            paths = resolve({}, source_root=source_root)
            ensure(paths)

            self.assertTrue(paths.foundation_root.is_dir())
            self.assertTrue(paths.assets_root.is_dir())
            self.assertTrue(paths.one_click_jobs_root.is_dir())
            self.assertTrue(paths.ip_memory_root.is_dir())

    def test_source_root_cannot_be_its_own_data_root(self):
        _ensure, resolve = self._module()
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "workbench"
            with self.assertRaisesRegex(ValueError, "data root"):
                resolve({"MANGO_DATA_ROOT": str(source_root)}, source_root=source_root)

    def test_file_cannot_be_used_as_runtime_root(self):
        _ensure, resolve = self._module()
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "workbench"
            invalid_root = Path(directory) / "not-a-directory"
            invalid_root.write_text("x", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "directory"):
                resolve({"MANGO_DATA_ROOT": str(invalid_root)}, source_root=source_root)

    def test_stateful_modules_follow_the_configured_data_root(self):
        with tempfile.TemporaryDirectory() as directory:
            data_root = Path(directory) / "runtime-data"
            code = """
import json
from app import content_foundation, ip_autofill, link_import_jobs, media_engines
from app import one_click_jobs, pipeline, platform_accounts, production_rules, viral_cover
from app.ip_memory_learning import IPMemoryLearning

learning = IPMemoryLearning(object())
print(json.dumps({
    'content_data': str(content_foundation.DATA_DIR),
    'content_foundation': str(content_foundation.FOUNDATION_DIR),
    'pipeline_jobs': str(pipeline.JOBS_DIR),
    'platform_accounts': str(platform_accounts.ACCOUNTS_PATH),
    'import_jobs': str(link_import_jobs.IMPORT_JOBS_DIR),
    'autofill': str(ip_autofill.LATEST_AUTOFILL_PATH),
    'rules': str(production_rules.RULES_PATH),
    'one_click': str(one_click_jobs.ONE_CLICK_DIR),
    'face_bin': str(viral_cover.FACE_SCORE_BIN),
    'segment_bin': str(viral_cover.PERSON_SEGMENTATION_BIN),
    'engine_settings': str(media_engines.ENGINE_SETTINGS_PATH),
    'secrets': str(media_engines.SECRET_PATH),
    'learning_root': str(learning.one_click_root),
}, ensure_ascii=False))
"""
            environment = {
                **os.environ,
                "MANGO_DATA_ROOT": str(data_root),
                "MANGO_CONFIG_ROOT": str(data_root / "runtime-config"),
            }
            result = subprocess.run(
                [sys.executable, "-c", code],
                cwd=ROOT,
                env=environment,
                check=True,
                text=True,
                capture_output=True,
            )
            payload = json.loads(result.stdout)

        expected_root = str(data_root.resolve())
        for key, value in payload.items():
            self.assertTrue(value.startswith(expected_root), f"{key} escaped runtime root: {value}")


if __name__ == "__main__":
    unittest.main()
