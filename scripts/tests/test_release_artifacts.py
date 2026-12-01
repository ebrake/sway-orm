"""Regression tests for the license gate used before publishing distributions."""

from __future__ import annotations

import importlib.util
import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "check_release_artifacts.py"
SPEC = importlib.util.spec_from_file_location("check_release_artifacts", MODULE_PATH)
assert SPEC and SPEC.loader
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class ReleaseArtifactTests(unittest.TestCase):
    def artifact(
        self,
        *,
        source=False,
        omit=None,
        unexpected_path=None,
        version="0.1.0",
        author=True,
        windows_newlines=False,
        description="",
        requires_python=">=3.15",
        requires_dist=None,
    ):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / ("package.tar.gz" if source else "package.whl")
        metadata = f"Name: {checker.PACKAGE}\nVersion: {version}\nRequires-Python: {requires_python}\n"
        if author:
            metadata += "Author-email: Nikita Ryzhenkov <nikita.ryzhenkoff@gmail.com>\n"
        if requires_dist:
            metadata += f"Requires-Dist: {requires_dist}\n"
        metadata += "\n" + description
        files = {
            "package/PKG-INFO"
            if source
            else "package.dist-info/METADATA": metadata.encode()
        }
        for label, contents in checker.expected_licenses().items():
            if label != omit:
                if windows_newlines:
                    contents = contents.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                files[f"package/licenses/{label}"] = contents
        if unexpected_path:
            files[unexpected_path] = b"Retired driver content"
        if source:
            with tarfile.open(path, "w:gz") as archive:
                for name, contents in files.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(contents)
                    archive.addfile(member, io.BytesIO(contents))
        else:
            with zipfile.ZipFile(path, "w") as archive:
                for name, contents in files.items():
                    archive.writestr(name, contents)
        return path

    def test_all_package_formats_preserve_licenses(self):
        for source in (False, True):
            with self.subTest(source=source):
                checker.validate_artifact(
                    self.artifact(source=source), checker.PACKAGE, "0.1.0"
                )

    def test_missing_upstream_license_fails(self):
        for source in (False, True):
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, "project MIT"),
            ):
                checker.validate_artifact(
                    self.artifact(source=source, omit="project MIT"),
                    checker.PACKAGE,
                    "0.1.0",
                )

    def test_relative_description_links_fail(self):
        for source in (False, True):
            for target in (
                "../../README.md",
                "../../docs/changelog.md",
                "../../docs/guide/connections.md",
            ):
                with (
                    self.subTest(source=source, target=target),
                    self.assertRaisesRegex(ValueError, "relative description link"),
                ):
                    checker.validate_artifact(
                        self.artifact(source=source, description=f"[Guide]({target})"),
                        checker.PACKAGE,
                        "0.1.0",
                    )

    def test_absolute_description_links_are_allowed(self):
        checker.validate_artifact(
            self.artifact(description="[Sway ORM](https://github.com/ebrake/sway-orm)"),
            checker.PACKAGE,
            "0.1.0",
        )

    def test_windows_line_endings_preserve_complete_license_text(self):
        for source in (False, True):
            with self.subTest(source=source):
                checker.validate_artifact(
                    self.artifact(source=source, windows_newlines=True),
                    checker.PACKAGE,
                    "0.1.0",
                )

    def test_retired_driver_content_fails(self):
        for source, path in (
            (True, "package/vendor/sqlx-postgres/src/lib.rs"),
            (True, "package/crates/sway-driver/Cargo.toml"),
            (False, "package.dist-info/licenses/vendor/sqlx-postgres/LICENSE-APACHE"),
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, "retired SQLx"),
            ):
                checker.validate_artifact(
                    self.artifact(source=source, unexpected_path=path),
                    checker.PACKAGE,
                    "0.1.0",
                )

    def test_wrong_version_fails(self):
        with self.assertRaisesRegex(ValueError, "name or version"):
            checker.validate_artifact(
                self.artifact(version="0.2.0"), checker.PACKAGE, "0.1.0"
            )

    def test_missing_author_fails(self):
        with self.assertRaisesRegex(ValueError, "author credit"):
            checker.validate_artifact(
                self.artifact(author=False), checker.PACKAGE, "0.1.0"
            )

    def test_wrong_python_requirement_fails(self):
        for source in (False, True):
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, "Python requirement"),
            ):
                checker.validate_artifact(
                    self.artifact(source=source, requires_python=">=3.10"),
                    checker.PACKAGE,
                    "0.1.0",
                )

    def test_undeclared_dependency_fails(self):
        for source in (False, True):
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, "undeclared dependency"),
            ):
                checker.validate_artifact(
                    self.artifact(source=source, requires_dist="unlisted-package>=1.0"),
                    checker.PACKAGE,
                    "0.1.0",
                )


if __name__ == "__main__":
    unittest.main()
