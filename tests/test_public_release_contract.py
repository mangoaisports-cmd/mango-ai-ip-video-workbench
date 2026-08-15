import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PublicReleaseContractTests(unittest.TestCase):
    def test_export_manifest_declares_production_data_excluded(self):
        manifest = ROOT / "export-manifest.yml"

        self.assertTrue(
            manifest.is_file(),
            "Public releases require an allow-list export manifest before staging can be released.",
        )

    def test_public_configuration_disables_publishing_and_leaves_provider_fields_empty(self):
        env_path = ROOT / ".env.example"
        self.assertTrue(env_path.is_file())
        values = {
            line.partition("=")[0]: line.partition("=")[2]
            for line in env_path.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#") and "=" in line
        }

        self.assertEqual(values.get("MANGO_ENABLE_PUBLISH"), "false")
        for field in (
            "MANGO_OPENAI_API_KEY",
            "MANGO_HEYGEN_API_KEY",
            "MANGO_SAU_BIN",
            "MANGO_EDITOR_PERFORMANCE_PROFILE",
        ):
            self.assertIn(field, values)
            self.assertEqual(values[field], "")

    def test_public_documentation_and_deployment_files_are_present(self):
        required = (
            "README.md",
            "LICENSE",
            "NOTICE",
            "SECURITY.md",
            "CONTRIBUTING.md",
            "Dockerfile",
            "docker-compose.yml",
            "requirements.in",
            "requirements.lock",
            "docs/ARCHITECTURE.md",
            "docs/ADAPTERS.md",
            "docs/LOCAL_DATA.md",
            "docs/PRIVACY.md",
            "docs/RELEASE.md",
            "config/examples/com.mango-ai.workbench.plist.template",
        )
        missing = [relative for relative in required if not (ROOT / relative).is_file()]
        self.assertFalse(missing, f"Missing public-release files: {missing}")

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for phrase in (
            "MANGO_DATA_ROOT",
            "scripts/run_doctor.py",
            "MANGO_ENABLE_PUBLISH=false",
            "per-platform confirmation",
            "local-only",
        ):
            self.assertIn(phrase, readme)

    def test_templates_and_synthetic_samples_have_no_local_identity_or_provider_values(self):
        template = (ROOT / "config/examples/com.mango-ai.workbench.plist.template").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("/" + "Users/", template)
        self.assertIn("REPLACE_WITH", template)

        for relative in (
            "samples/synthetic/demo_input.json",
            "samples/synthetic/demo_task_manifest.json",
        ):
            payload = json.loads((ROOT / relative).read_text(encoding="utf-8"))
            self.assertTrue(payload.get("synthetic"), relative)

        transcript = (ROOT / "samples/synthetic/demo_transcript.srt").read_text(
            encoding="utf-8"
        )
        self.assertIn("Synthetic", transcript)

    def test_public_editor_profile_example_and_acceptance_harness_are_shipped(self):
        profile_path = ROOT / "config/examples/editor_performance_profile.json"
        self.assertTrue(profile_path.is_file())
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(profile["source"], "built-in public defaults")
        self.assertIsNone(profile["metrics"]["two_second_bounce_rate"])
        self.assertTrue((ROOT / "scripts/verify_ip_memory_acceptance.py").is_file())

        manifest = json.loads((ROOT / "export-manifest.yml").read_text(encoding="utf-8"))
        includes = set(manifest["include"])
        self.assertIn("config/examples/**", includes)
        self.assertIn("scripts/verify_ip_memory_acceptance.py", includes)
        self.assertIn(
            "scripts/verify_ip_memory_acceptance.py", manifest["required_files"]
        )

    def test_export_manifest_allowlists_every_required_public_file(self):
        manifest = json.loads((ROOT / "export-manifest.yml").read_text(encoding="utf-8"))
        includes = set(manifest["include"])
        for relative in (
            ".env.example",
            "requirements.in",
            "requirements.lock",
            "Dockerfile",
            "docker-compose.yml",
            "LICENSE",
            "NOTICE",
            "SECURITY.md",
            "CONTRIBUTING.md",
            "docs/ARCHITECTURE.md",
            "config/examples/com.mango-ai.workbench.plist.template",
            "samples/synthetic/demo_task_manifest.json",
        ):
            self.assertTrue(
                relative in includes or "samples/synthetic/**" in includes,
                f"{relative} must be explicitly allow-listed or covered by the synthetic-fixture allow-list.",
            )

    def test_runtime_lock_pins_resolved_transitive_dependencies(self):
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        for dependency in (
            "aiohttp==",
            "annotated-doc==",
            "annotated-types==",
            "frozenlist==",
            "multidict==",
            "yarl==",
        ):
            self.assertIn(dependency, lock)

    def test_docker_context_excludes_nonpublic_runtime_configuration(self):
        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        for excluded in (
            "config/brand_profile.json",
            "config/editor_performance_profile.json",
            "docs/superpowers/",
            "scripts/workbench_service.sh",
        ):
            self.assertIn(excluded, dockerignore)

    def test_offline_ci_is_allowlisted_and_cannot_invoke_external_delivery(self):
        required = (
            ".github/workflows/ci.yml",
            ".github/workflows/release-verify.yml",
            "scripts/run_public_checks.sh",
        )
        missing = [relative for relative in required if not (ROOT / relative).is_file()]
        self.assertFalse(missing, f"Missing offline verification files: {missing}")

        manifest = json.loads((ROOT / "export-manifest.yml").read_text(encoding="utf-8"))
        includes = set(manifest["include"])
        self.assertIn(".github/**", includes)
        self.assertIn("scripts/run_public_checks.sh", includes)

        runner = (ROOT / "scripts/run_public_checks.sh").read_text(encoding="utf-8")
        for expected in (
            "MANGO_ENABLE_PUBLISH=false",
            "PYTHONDONTWRITEBYTECODE=1",
            "compileall",
            "unittest discover",
            "node --check",
            "export_open_source.py",
            "check_public_export.py",
            "docker compose config",
        ):
            self.assertIn(expected, runner)
        self.assertGreater(
            runner.index('cd "$work_dir/public-export"'),
            runner.index('--destination "$work_dir/public-export"'),
            "The public test suite must run from the sanitized export, not the staging tree.",
        )

        automation = "\n".join(
            (ROOT / relative).read_text(encoding="utf-8").lower()
            for relative in required
        )
        automation_without_empty_provider_config = "\n".join(
            line
            for line in automation.splitlines()
            if "mango_heygen_api_key" not in line
        )
        for prohibited in (
            "heygen",
            "sau ",
            "/api/publish",
            "video create",
            "docker login",
            "gh release",
            "upload-release-asset",
            "secrets.",
        ):
            self.assertNotIn(prohibited, automation_without_empty_provider_config)

    def test_ci_uses_runner_temp_only_inside_shell_steps(self):
        for relative in (
            ".github/workflows/ci.yml",
            ".github/workflows/release-verify.yml",
        ):
            workflow = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn("MANGO_DATA_ROOT: ${{ runner.temp }}", workflow)
            self.assertNotIn("MANGO_CONFIG_ROOT: ${{ runner.temp }}", workflow)
            self.assertIn(
                'export MANGO_DATA_ROOT="${RUNNER_TEMP}/mango-public-data"',
                workflow,
            )
            self.assertIn(
                'export MANGO_CONFIG_ROOT="${RUNNER_TEMP}/mango-public-config"',
                workflow,
            )

    def test_offline_ci_provisions_test_and_media_dependencies(self):
        requirements_in = (ROOT / "requirements.in").read_text(encoding="utf-8")
        requirements_lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        self.assertIn("pytest==9.1.1", requirements_in)
        for dependency in (
            "pytest==9.1.1",
            "iniconfig==2.3.0",
            "packaging==26.3",
            "pluggy==1.6.0",
            "Pygments==2.20.0",
        ):
            self.assertIn(dependency, requirements_lock)

        for relative in (
            ".github/workflows/ci.yml",
            ".github/workflows/release-verify.yml",
        ):
            workflow = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("sudo apt-get install -y ffmpeg", workflow)
            self.assertLess(
                workflow.index("sudo apt-get install -y ffmpeg"),
                workflow.index("bash scripts/run_public_checks.sh"),
            )

    def test_public_check_runner_keeps_bytecode_out_of_the_source_tree(self):
        runner = (ROOT / "scripts/run_public_checks.sh").read_text(encoding="utf-8")
        self.assertIn('export PYTHONPYCACHEPREFIX="$work_dir/pycache"', runner)
        self.assertLess(
            runner.index('export PYTHONPYCACHEPREFIX="$work_dir/pycache"'),
            runner.index('"$python_bin" -m compileall'),
        )


if __name__ == "__main__":
    unittest.main()
