"""Render the changelog as a GitHub release body with absolute links.

The changelog links to other documentation pages with relative paths so MkDocs
can resolve them. GitHub resolves the same paths against the release page URL,
so this script rewrites each one to the file at the release tag.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from urllib.parse import quote

REPOSITORY = "https://github.com/ebrake/sway-orm"
ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"(\]\()([^)\s]+)(\))")
ABSOLUTE = ("https://", "http://", "mailto:")


def render(changelog: Path, ref: str, root: Path = ROOT) -> str:
    """Return the changelog text with relative links pointing at ``ref``."""
    changelog = changelog.resolve()
    root = root.resolve()
    base = f"{REPOSITORY}/blob/{quote(ref, safe='')}/"

    def rewrite(match: re.Match[str]) -> str:
        target = match.group(2)
        if target.startswith(ABSOLUTE):
            return match.group(0)
        path, separator, anchor = target.partition("#")
        resolved = (changelog.parent / path).resolve() if path else changelog
        if not resolved.is_relative_to(root):
            raise ValueError(f"changelog link leaves the repository: {target}")
        if not resolved.is_file():
            raise ValueError(f"changelog link target does not exist: {target}")
        url = base + resolved.relative_to(root).as_posix() + separator + anchor
        return match.group(1) + url + match.group(3)

    return LINK.sub(rewrite, changelog.read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("changelog", type=Path)
    parser.add_argument("--ref", required=True, help="Release tag the links point at")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(render(args.changelog, args.ref), encoding="utf-8")


if __name__ == "__main__":
    main()
