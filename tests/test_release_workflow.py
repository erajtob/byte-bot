"""B36 guarded release workflow and evidence tests."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
EVIDENCE_SCRIPT = ROOT / "scripts" / "release_evidence.py"

_spec = importlib.util.spec_from_file_location("release_evidence", EVIDENCE_SCRIPT)
assert _spec is not None and _spec.loader is not None
release_evidence = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_evidence)


class ReleaseEvidenceTests(unittest.TestCase):
    def test_evidence_records_exact_artifacts_commit_version_and_checksums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            output = root / "evidence"
            gh_output = root / "github-output"
            dist.mkdir()
            wheel = dist / "byte_bot-0.1.2-py3-none-any.whl"
            sdist = dist / "byte_bot-0.1.2.tar.gz"
            wheel.write_bytes(b"wheel")
            sdist.write_bytes(b"sdist")

            with patch.dict(
                os.environ,
                {
                    "GITHUB_SHA": "a" * 40,
                    "GITHUB_REF": "refs/heads/main",
                    "GITHUB_WORKFLOW": "Release candidate",
                    "GITHUB_RUN_ID": "12345",
                },
                clear=False,
            ):
                release_evidence.write_evidence(dist, output, gh_output)

            sums = (output / "SHA256SUMS").read_text(encoding="utf-8")
            self.assertIn(hashlib.sha256(b"wheel").hexdigest(), sums)
            self.assertIn(hashlib.sha256(b"sdist").hexdigest(), sums)
            self.assertIn(wheel.name, sums)
            self.assertIn(sdist.name, sums)

            provenance = json.loads((output / "provenance.json").read_text(encoding="utf-8"))
            self.assertEqual(provenance["project"], "byte-bot")
            self.assertEqual(provenance["version"], "0.1.2")
            self.assertEqual(provenance["source_version"], "0.1.2")
            self.assertEqual(provenance["source_commit"], "a" * 40)
            self.assertEqual(provenance["source_ref"], "refs/heads/main")
            self.assertRegex(provenance["uv"], r"^uv \d")
            self.assertEqual(len(provenance["artifacts"]), 2)
            self.assertEqual(gh_output.read_text(encoding="utf-8"), "version=0.1.2\n")

    def test_tag_must_exactly_match_package_version(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v9.9.9"},
                clear=False,
            ),
            self.assertRaisesRegex(RuntimeError, "expected v0.1.2"),
        ):
            release_evidence.validate_ref("0.1.2")

    def test_extra_distribution_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            (dist / "byte_bot-0.1.2-py3-none-any.whl").write_bytes(b"wheel")
            (dist / "byte_bot-0.1.2.tar.gz").write_bytes(b"sdist")
            (dist / ".gitignore").write_text("*\n", encoding="utf-8")
            release_evidence.expected_artifacts(dist, "byte-bot", "0.1.2")
            (dist / "unexpected.zip").write_bytes(b"extra")
            with self.assertRaisesRegex(RuntimeError, "exactly the expected"):
                release_evidence.expected_artifacts(dist, "byte-bot", "0.1.2")


class ReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_every_action_is_pinned_to_full_commit(self) -> None:
        uses = [
            line.strip().removeprefix("uses: ").split(" #", 1)[0]
            for line in self.text.splitlines()
            if line.strip().startswith("uses: ")
        ]
        self.assertTrue(uses)
        for value in uses:
            self.assertRegex(value, r"^[^@\s]+@[0-9a-f]{40}$")

    def test_build_is_read_only_and_runs_full_release_gate(self) -> None:
        self.assertIn("permissions:\n  contents: read", self.text)
        self.assertNotIn("id-token: write", self.text)
        for command in (
            "python -m unittest discover -s tests -v",
            "ruff check .",
            "scripts/check_public_surface.py .",
            "scripts/render_public_assets.py --check",
            "git diff --check",
            "scripts/check_distribution.py dist",
            "scripts/release_evidence.py dist",
        ):
            self.assertIn(command, self.text)

    def test_build_workflow_has_no_publish_authority(self) -> None:
        trigger = self.text.split("permissions:", 1)[0]
        self.assertNotIn("pull_request:", trigger)
        self.assertNotIn("pull_request_target:", trigger)
        self.assertIn('tags:\n      - "v*"', trigger)
        for forbidden in (
            "publish-testpypi",
            "verify-testpypi",
            "pypa/gh-action-pypi-publish",
            "test.pypi.org",
            "upload.pypi.org",
            "id-token: write",
            "environment:",
            "password:",
            "username:",
            "secrets.",
        ):
            self.assertNotIn(forbidden, self.text)

    def test_public_candidate_contains_release_build_but_no_publish_credentials(self) -> None:
        required = (
            ".github/workflows/release.yml",
            "scripts/release_evidence.py",
            "tests/test_release_workflow.py",
        )
        for relative in required:
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_release_candidate_only_uploads_build_and_evidence_artifacts(self) -> None:
        self.assertIn("name: python-package-distributions", self.text)
        self.assertIn("name: release-evidence", self.text)
        self.assertEqual(self.text.count("actions/upload-artifact@"), 2)
        self.assertNotIn("actions/download-artifact@", self.text)


if __name__ == "__main__":
    unittest.main()
