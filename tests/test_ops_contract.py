from __future__ import annotations

import tomllib
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class OperationsContractTests(unittest.TestCase):
    def test_user_service_has_safe_restart_and_session_contract(self):
        unit = (ROOT / "kobra-osd.service.example").read_text(encoding="utf-8")
        for directive in (
            "After=graphical-session.target",
            "PartOf=graphical-session.target",
            "WorkingDirectory=%h/kobra-s1-osd",
            "EnvironmentFile=-%h/.config/kobra-osd/environment",
            "UMask=0077",
            "Restart=on-failure",
            "TimeoutStopSec=15",
            "KillSignal=SIGINT",
        ):
            self.assertIn(directive, unit)
        self.assertNotIn("Environment=DISPLAY", unit)

    def test_packaging_declares_entrypoint_and_all_runtime_modules(self):
        with (ROOT / "pyproject.toml").open("rb") as stream:
            project = tomllib.load(stream)
        self.assertEqual(project["project"]["scripts"]["kobra-osd"], "cli:main")
        modules = set(project["tool"]["setuptools"]["py-modules"])
        for module in (
            "camera",
            "cli",
            "cloud_camera",
            "config",
            "cloud_history",
            "domain",
            "domain_models",
            "desktop_integration",
            "alert_rules",
            "eta_estimator",
            "errors",
            "gtk_record_views",
            "gtk_fleet_overview",
            "kobra_osd",
            "print_annotations",
            "printer_files",
            "printer_profiles",
            "printer_session",
            "redaction",
            "spool_inventory",
            "telemetry",
            "telemetry_timeline",
        ):
            self.assertIn(module, modules)
        self.assertNotIn("exclude-package-data", project["tool"].get("setuptools", {}))

    def test_ci_and_docs_do_not_use_unsupported_pytest_flags(self):
        paths = [ROOT / "README.md", ROOT / "ARCHITECTURE.md", ROOT / ".github" / "workflows" / "ci.yml"]
        for path in paths:
            self.assertNotIn("--no-skips", path.read_text(encoding="utf-8"))

    def test_live_fixture_identifies_library_and_sampling_limits(self):
        fixture = json.loads((ROOT / "tests" / "fixtures" / "live_lan_observation.json").read_text(encoding="utf-8"))
        self.assertEqual(fixture["library"], {"name": "anycubic-lan", "version": "0.1.3"})
        self.assertGreaterEqual(fixture["observed_state_updates"], 1)
        self.assertIn("chamber sensor", fixture["not_reported_in_sampling"])

    def test_user_service_installer_is_guarded_and_reproducible(self):
        script = (ROOT / "scripts" / "install-user-service.sh").read_text(encoding="utf-8")
        for command in (
            "python3 -m venv .venv",
            "systemctl --user daemon-reload",
            "systemctl --user enable --now kobra-osd.service",
            "chmod 0644",
        ):
            self.assertIn(command, script)
        self.assertIn("%h/kobra-s1-osd", script)

    def test_wheel_builder_cleans_only_generated_project_artifacts(self):
        script = (ROOT / "scripts" / "build-wheel.sh").read_text(encoding="utf-8")
        self.assertIn('"${repo_dir}/build"', script)
        self.assertIn('"${repo_dir}/dist"', script)
        self.assertIn('"${repo_dir}/kobra_s1_osd.egg-info"', script)
        self.assertIn("-m build --wheel --no-isolation", script)


if __name__ == "__main__":
    unittest.main()
