"""Verify package identity, upstream attribution, and bundled release licenses."""

from __future__ import annotations

import argparse
import re
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "sway-orm"
CONFIG = ROOT / "pyproject.toml"


def expected_licenses() -> dict[str, bytes]:
    licenses = {"project MIT": (ROOT / "LICENSE.md").read_bytes()}
    if b"Copyright (c) 2025 Nikita Ryzhenkov" not in licenses["project MIT"]:
        raise ValueError("Original copyright notice is missing")
    if b"Copyright (c) 2026 E Brake" not in licenses["project MIT"]:
        raise ValueError("Sway ORM copyright notice is missing")
    return licenses


def dependency_name(requirement: str) -> str:
    match = re.match(r"[a-zA-Z0-9._-]+", requirement.lstrip())
    if match is None:
        raise ValueError(f"Invalid dependency: {requirement}")
    return re.sub(r"[-_.]+", "-", match[0]).lower()


def validate_artifact(path: Path, package: str, version: str) -> None:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            files = {
                name: archive.read(name)
                for name in names
                if "license" in name.lower() or name.endswith(".dist-info/METADATA")
            }
        metadata = [
            value
            for name, value in files.items()
            if name.endswith(".dist-info/METADATA")
        ]
    elif path.name.endswith(".tar.gz"):
        with tarfile.open(path) as archive:
            names = archive.getnames()
            files = {}
            for member in archive.getmembers():
                if member.isfile() and (
                    "license" in member.name.lower()
                    or member.name.endswith("/PKG-INFO")
                ):
                    stream = archive.extractfile(member)
                    if stream is not None:
                        files[member.name] = stream.read()
        metadata = [
            value for name, value in files.items() if name.endswith("/PKG-INFO")
        ]
    else:
        raise ValueError(f"Unsupported release artifact: {path.name}")

    for name in names:
        if {"sqlx-postgres", "sway-driver"}.intersection(name.split("/")):
            raise ValueError(f"{path.name}: retired SQLx driver content: {name}")

    if not metadata:
        raise ValueError(f"{path.name}: package metadata is missing")
    project = tomllib.loads(CONFIG.read_text())["project"]
    declared_dependencies = {dependency_name(item) for item in project["dependencies"]}
    for extra in project.get("optional-dependencies", {}).values():
        declared_dependencies.update(map(dependency_name, extra))
    for raw in metadata:
        headers = BytesParser().parsebytes(raw)
        if headers["Name"] != package or headers["Version"] != version:
            raise ValueError(
                f"{path.name}: package name or version does not match "
                f"{package} {version}"
            )
        for requirement in headers.get_all("Requires-Dist", []):
            if dependency_name(requirement) not in declared_dependencies:
                raise ValueError(f"{path.name}: undeclared dependency: {requirement}")
        requires_python = project["requires-python"]
        if headers["Requires-Python"] != requires_python:
            raise ValueError(
                f"{path.name}: Python requirement must be {requires_python}"
            )
        if "Nikita Ryzhenkov" not in str(headers.get("Author-email", "")) + str(
            headers.get("Author", "")
        ):
            raise ValueError(f"{path.name}: original author credit is missing")
        for target in re.findall(r"\]\(([^)\s]+)\)", str(headers.get_payload())):
            if not target.startswith(("https://", "http://", "mailto:", "#")):
                raise ValueError(f"{path.name}: relative description link: {target}")
    bundled = [
        value.replace(b"\r\n", b"\n").strip()
        for name, value in files.items()
        if "license" in name.lower()
    ]
    for label, content in expected_licenses().items():
        if content.replace(b"\r\n", b"\n").strip() not in bundled:
            raise ValueError(
                f"{path.name}: complete {label} license/copyright notice is missing"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--package", choices=[PACKAGE], required=True)
    args = parser.parse_args()
    match = re.search(r'^version = "([^"\n]+)"$', CONFIG.read_text(), re.MULTILINE)
    if match is None:
        raise ValueError(f"A static release version is required in {CONFIG}")
    version = match.group(1)
    prefix = args.package.replace("-", "_") + "-"
    artifacts = sorted(
        path
        for path in args.directory.iterdir()
        if path.name.startswith(prefix)
        and (path.suffix == ".whl" or path.name.endswith(".tar.gz"))
    )
    if not any(path.suffix == ".whl" for path in artifacts) or not any(
        path.name.endswith(".tar.gz") for path in artifacts
    ):
        raise ValueError("A source distribution and at least one wheel are required")
    for path in artifacts:
        validate_artifact(path, args.package, version)
        print(f"Verified identity, attribution, and licenses: {path.name}")


if __name__ == "__main__":
    main()
