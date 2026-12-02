"""Regression tests for the GitHub release body renderer."""

from __future__ import annotations

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "render_release_notes.py"
SPEC = importlib.util.spec_from_file_location("render_release_notes", MODULE_PATH)
assert SPEC and SPEC.loader
renderer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(renderer)

BLOB = "https://github.com/ebrake/sway-orm/blob/v1.2.3/"


class RenderReleaseNotesTests(unittest.TestCase):
    def repository(self, changelog: str) -> tuple[Path, Path]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "docs" / "guide").mkdir(parents=True)
        (root / "docs" / "guide" / "connections.md").write_text("# Connections\n")
        (root / "README.md").write_text("# Sway\n")
        path = root / "docs" / "changelog.md"
        path.write_text(changelog)
        return path, root

    def test_relative_links_point_at_the_release_tag(self):
        path, root = self.repository(
            "- [Settings](guide/connections.md#connection-timeouts)\n"
            "- [Readme](../README.md)\n"
            "- [Below](#100)\n"
        )
        self.assertEqual(
            renderer.render(path, "v1.2.3", root),
            f"- [Settings]({BLOB}docs/guide/connections.md#connection-timeouts)\n"
            f"- [Readme]({BLOB}README.md)\n"
            f"- [Below]({BLOB}docs/changelog.md#100)\n",
        )

    def test_absolute_links_are_unchanged(self):
        text = "[Repo](https://github.com/ebrake/sway-orm) [Mail](mailto:a@example.com)\n"
        path, root = self.repository(text)
        self.assertEqual(renderer.render(path, "v1.2.3", root), text)

    def test_missing_targets_fail(self):
        path, root = self.repository("[Gone](guide/missing.md)\n")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            renderer.render(path, "v1.2.3", root)

    def test_targets_outside_the_repository_fail(self):
        path, root = self.repository("[Out](../../outside.md)\n")
        with self.assertRaisesRegex(ValueError, "leaves the repository"):
            renderer.render(path, "v1.2.3", root)

    def test_project_changelog_has_no_relative_links_after_rendering(self):
        rendered = renderer.render(renderer.ROOT / "docs" / "changelog.md", "v0.0.0")
        for target in re.findall(r"\]\(([^)\s]+)\)", rendered):
            self.assertTrue(target.startswith(renderer.ABSOLUTE), target)


if __name__ == "__main__":
    unittest.main()
