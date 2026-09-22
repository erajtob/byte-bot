from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "check_public_surface",
    ROOT / "scripts" / "check_public_surface.py",
)
assert _spec is not None and _spec.loader is not None
surface = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(surface)


class PublicSurfaceTests(unittest.TestCase):
    def test_repository_public_surface_is_clean(self) -> None:
        self.assertEqual(surface.check(ROOT), [])

    def test_non_public_project_repository_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in surface.REQUIRED_PUBLIC_SURFACE:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if relative.endswith(".yml"):
                    path.write_text(
                        "permissions:\n  contents: read\n"
                        "steps:\n  - uses: actions/checkout@"
                        + ("a" * 40)
                        + "\n",
                        encoding="utf-8",
                    )
                else:
                    path.write_text("safe\n", encoding="utf-8")
            (root / "README.md").write_text(
                "see https://github.com/erajtob/" + "not-the-public-repo\n",
                encoding="utf-8",
            )
            failures = surface.check(root)
            self.assertTrue(
                any("non-public project repository" in failure for failure in failures)
            )

    def test_broken_or_escaping_markdown_link_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            readme = root / "README.md"
            readme.write_text("[missing](docs/nope.md)\n[escape](../secret)\n")
            failures = surface.check_markdown_links(root, readme)
            self.assertEqual(len(failures), 2)

    def test_legacy_product_name_is_rejected_without_storing_it_literally(self) -> None:
        legacy = "byte" + "status" + "bot"
        self.assertTrue(surface.LEGACY_PRODUCT_RE.search(legacy))

    def test_internal_process_wording_variants_are_rejected(self) -> None:
        variants = (
            "private" + " development",
            "private" + "-development",
            "private" + "_development",
            "Chat" + "GPT",
            "As" + "tra",
            "GPT" + "-review",
        )
        for value in variants:
            with self.subTest(value=value):
                self.assertTrue(surface.PRIVATE_PROCESS_RE.search(value))

    def test_existing_link_to_non_public_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            readme = root / "README.md"
            hidden = root / "internal.md"
            readme.write_text("[internal](internal.md)\n", encoding="utf-8")
            hidden.write_text("private\n", encoding="utf-8")
            failures = surface.check_markdown_links(root, readme, {"README.md"})
            self.assertTrue(any("non-public file" in failure for failure in failures))

    def test_workflow_requires_pinned_read_only_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workflow = root / ".github/workflows/ci.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_text(
                "permissions:\n  contents: write\n"
                "steps:\n  - uses: actions/checkout@main\n",
                encoding="utf-8",
            )
            failures = surface.check_workflow(root, ".github/workflows/ci.yml")
            self.assertTrue(any("not pinned" in failure for failure in failures))
            self.assertTrue(any("read-only" in failure for failure in failures))
            self.assertTrue(any("forbidden workflow authority" in failure for failure in failures))

    def test_public_security_workflow_keeps_five_scanners(self) -> None:
        text = (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
        for marker in (
            "gitleaks detect --no-git --source . --redact",
            "bandit -q -r -ll src",
            "semgrep scan",
            "pip-audit",
            "trivy fs --scanners vuln,secret,misconfig",
        ):
            self.assertIn(marker, text)
        self.assertIn(
            "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
            text,
        )


if __name__ == "__main__":
    unittest.main()
