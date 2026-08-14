from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.hyperframes_renderer import (
    DEFAULT_RUNTIME_DIR,
    _run_command,
    author_hyperframes_project,
    hyperframes_preflight,
    render_hyperframes_primary,
)


class HyperFramesRendererTests(unittest.TestCase):
    def test_default_runtime_requires_explicit_configuration(self) -> None:
        self.assertIsNone(DEFAULT_RUNTIME_DIR)

        result = hyperframes_preflight(None)

        self.assertFalse(result["ready"])
        self.assertIn("runtime_configuration", result["missing"])

    def test_run_command_preserves_the_caller_path(self) -> None:
        completed = Mock(
            returncode=0,
            stdout="",
            stderr="",
        )
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, {"PATH": "/test/bin"}),
            patch("app.hyperframes_renderer.subprocess.run", return_value=completed) as run,
        ):
            _run_command(["hyperframes", "lint"], cwd=Path(temp))

        self.assertEqual(run.call_args.kwargs["env"]["PATH"], "/test/bin")

    def test_preflight_finds_homebrew_tools_when_service_path_is_minimal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = root / "runtime"
            binary = runtime / "node_modules" / ".bin" / "hyperframes"
            gsap = runtime / "node_modules" / "gsap" / "dist" / "gsap.min.js"
            node = root / "bin" / "node"
            ffmpeg = root / "bin" / "ffmpeg"
            for path in (binary, gsap, node, ffmpeg):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
            with (
                patch("app.hyperframes_renderer.shutil.which", return_value=None),
                patch(
                    "app.hyperframes_renderer.KNOWN_TOOL_PATHS",
                    {"node": (node,), "ffmpeg": (ffmpeg,)},
                    create=True,
                ),
                patch(
                    "app.hyperframes_renderer.subprocess.check_output",
                    return_value="v26.3.0\n",
                ),
            ):
                result = hyperframes_preflight(runtime)

        self.assertTrue(result["ready"])
        self.assertEqual(result["node_path"], str(node))
        self.assertEqual(result["ffmpeg_path"], str(ffmpeg))

    def test_authored_project_is_deterministic_and_uses_frozen_script(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.mp4"
            source.write_bytes(b"video")
            script = "冻结文案第一句。冻结文案第二句。"
            segments = [
                {"start": 0.0, "end": 2.0, "text": "冻结文案第一句"},
                {"start": 2.0, "end": 4.0, "text": "冻结文案第二句"},
            ]
            scene_plan = {"visual_beat_plan": {"beats": []}}
            selection = {
                "style_id": "dense_ip_talk",
                "style_version": "1.0.0",
                "parameters": {},
            }
            brand = {"colors": {"background": "#0B0D10", "accent": "#F04B2A"}}
            profile_snapshot_binding = {
                "ip_id": "ip-fixture",
                "content_lane_id": "lane-fixture",
                "profile_version": 4,
                "profile_snapshot_id": "snapshot-fixture",
                "profile_snapshot_sha256": "sha256:fixture",
            }
            first = author_hyperframes_project(
                source,
                root / "a",
                script,
                segments,
                scene_plan,
                selection,
                brand,
                profile_snapshot_binding=profile_snapshot_binding,
            )
            second = author_hyperframes_project(
                source,
                root / "b",
                script,
                segments,
                scene_plan,
                selection,
                brand,
                profile_snapshot_binding=profile_snapshot_binding,
            )
            first_html = Path(first["index_html"]).read_text(encoding="utf-8")
            second_html = Path(second["index_html"]).read_text(encoding="utf-8")
            self.assertEqual(first_html, second_html)
            self.assertIn("冻结文案第一句", first_html)
            self.assertNotIn("Math.random", first_html)
            self.assertIn('data-composition-id="main"', first_html)
            self.assertIn('gsap.timeline({ paused: true })', first_html)
            self.assertIn(
                "// Semantic directional-blur transition 1 -> 2\n"
                'tl.to("#scene-1"',
                first_html,
            )
            self.assertIn(
                'tl.to("#scene-1", { filter: "blur(12px)", opacity: 0, '
                'duration: 0.18, ease: "power2.in" }, 1.820);',
                first_html,
            )
            self.assertIn(
                'tl.fromTo("#scene-2", { filter: "blur(12px)", opacity: 0, '
                'scale: 0.985 }, { filter: "blur(0px)", opacity: 1, scale: 1, '
                'duration: 0.18, ease: "power2.out" }, 2.000);',
                first_html,
            )
            self.assertNotIn("x: -120", first_html)
            self.assertNotIn("x: 120", first_html)
            self.assertNotIn('.scene-content", { opacity: 0', first_html)
            self.assertIn(
                ".scene-content i{width:max-content;padding:8px 13px;"
                "border:2px solid #F04B2A;border-radius:4px;"
                "background:#0B0D10;color:#F5F7FA",
                first_html,
            )
            manifest = json.loads(
                Path(first["manifest"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                manifest["profile_snapshot"], profile_snapshot_binding
            )

    def test_missing_runtime_returns_repair_required_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.mp4"
            source.write_bytes(b"video")
            result = render_hyperframes_primary(
                source_video=source,
                output_dir=root / "output",
                approved_script="冻结文案。",
                aligned_segments=[{"start": 0.0, "end": 2.0, "text": "冻结文案"}],
                scene_plan={"visual_beat_plan": {"beats": []}},
                style_selection={
                    "style_id": "dense_ip_talk",
                    "style_version": "1.0.0",
                    "parameters": {},
                },
                brand_profile={
                    "colors": {"background": "#0B0D10", "accent": "#F04B2A"}
                },
                runtime_dir=root / "missing",
            )
            self.assertEqual(result["state"], "render_repair_required")
            self.assertFalse(result["fallback_used"])
            self.assertEqual(result["failed_stage"], "preflight")
            self.assertTrue(Path(result["project_dir"]).is_dir())

    def test_hyperframes_rejects_incomplete_profile_snapshot_binding(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.mp4"
            source.write_bytes(b"video")
            with self.assertRaisesRegex(ValueError, "IP 资料冻结快照绑定不完整"):
                author_hyperframes_project(
                    source,
                    root / "project",
                    "冻结文案。",
                    [{"start": 0.0, "end": 2.0, "text": "冻结文案"}],
                    {"visual_beat_plan": {"beats": []}},
                    {"style_id": "dense_ip_talk", "parameters": {}},
                    {},
                    profile_snapshot_binding={
                        "profile_snapshot_id": "snapshot-fixture"
                    },
                )


if __name__ == "__main__":
    unittest.main()
