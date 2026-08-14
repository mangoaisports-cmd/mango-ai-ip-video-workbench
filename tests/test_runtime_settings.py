import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class RuntimeSettingsTests(unittest.TestCase):
    def _module(self):
        module_path = ROOT / "app" / "runtime_settings.py"
        self.assertTrue(
            module_path.is_file(),
            "Public runtime settings must explicitly close publishing and optional providers by default.",
        )
        from app.runtime_paths import resolve_runtime_paths
        from app.runtime_settings import resolve_runtime_settings

        return resolve_runtime_paths, resolve_runtime_settings

    def test_defaults_close_publishing_and_leave_adapters_unconfigured(self):
        resolve_paths, resolve_settings = self._module()
        with tempfile.TemporaryDirectory() as directory:
            paths = resolve_paths({}, source_root=Path(directory) / "workbench")
            settings = resolve_settings({}, paths=paths)

        self.assertFalse(settings.publishing_enabled)
        self.assertIsNone(settings.sau_root)
        self.assertIsNone(settings.sau_bin)
        self.assertIsNone(settings.ffmpeg_bin)
        self.assertIsNone(settings.hyperframes_runtime_dir)
        self.assertIsNone(settings.hyperframes_bin)
        self.assertIsNone(settings.heygen_bin)
        self.assertIsNone(settings.jianying_skill_root)
        self.assertEqual(settings.cover_font_paths, ())
        self.assertEqual(settings.publishing_status, "disabled")

    def test_publishing_requires_an_explicit_true_value(self):
        resolve_paths, resolve_settings = self._module()
        with tempfile.TemporaryDirectory() as directory:
            paths = resolve_paths({}, source_root=Path(directory) / "workbench")
            self.assertFalse(resolve_settings({"MANGO_ENABLE_PUBLISH": "yes"}, paths=paths).publishing_enabled)
            self.assertTrue(resolve_settings({"MANGO_ENABLE_PUBLISH": "true"}, paths=paths).publishing_enabled)

    def test_relative_adapter_paths_are_source_relative(self):
        resolve_paths, resolve_settings = self._module()
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "workbench"
            paths = resolve_paths({}, source_root=source_root)
            settings = resolve_settings(
                {
                    "MANGO_ENABLE_PUBLISH": "true",
                    "MANGO_SAU_ROOT": "integrations/publisher",
                    "MANGO_SAU_BIN": "integrations/publisher/bin/sau",
                    "MANGO_FFMPEG": "bin/ffmpeg",
                    "MANGO_HYPERFRAMES_RUNTIME_DIR": "integrations/hyperframes",
                    "MANGO_HYPERFRAMES_BIN": "integrations/hyperframes/node_modules/.bin/hyperframes",
                    "MANGO_JY_SKILL_ROOT": "integrations/jianying-editor",
                    "MANGO_COVER_FONT_PATHS": "assets/fonts/NotoSansCJKsc-Bold.otf",
                },
                paths=paths,
            )

        self.assertEqual(settings.sau_root, source_root.resolve() / "integrations" / "publisher")
        self.assertEqual(settings.sau_bin, source_root.resolve() / "integrations" / "publisher" / "bin" / "sau")
        self.assertEqual(settings.ffmpeg_bin, source_root.resolve() / "bin" / "ffmpeg")
        self.assertEqual(
            settings.hyperframes_runtime_dir,
            source_root.resolve() / "integrations" / "hyperframes",
        )
        self.assertEqual(
            settings.hyperframes_bin,
            source_root.resolve()
            / "integrations"
            / "hyperframes"
            / "node_modules"
            / ".bin"
            / "hyperframes",
        )
        self.assertEqual(
            settings.jianying_skill_root,
            source_root.resolve() / "integrations" / "jianying-editor",
        )
        self.assertEqual(
            settings.cover_font_paths,
            (source_root.resolve() / "assets" / "fonts" / "NotoSansCJKsc-Bold.otf",),
        )


if __name__ == "__main__":
    unittest.main()
