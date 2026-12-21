"""Keep the vendored shared core identical across the team repositories.

The core (``src/teamcore`` and its tests in ``tests/core``) is copied into every team repository
so each one installs and runs on its own. ``tests/core/core.sha256`` records a checksum of every
core file, and ``tests/core/test_vendored.py`` fails when a copy no longer matches it.

    python scripts/sync_core.py --record          # after changing the core here
    python scripts/sync_core.py ../lead-research  # copy this repository's core over there
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PARTS = (Path("src/teamcore"), Path("tests/core"))
MANIFEST = Path("tests/core/core.sha256")


def core_files(root: Path) -> list[Path]:
    files = [
        path.relative_to(root)
        for part in PARTS
        for path in (root / part).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    return sorted(f for f in files if f != MANIFEST)


def _normalised(path: Path) -> bytes:
    """File bytes with Windows line endings folded, so a CRLF checkout still matches."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def checksums(root: Path) -> str:
    lines = [
        f"{hashlib.sha256(_normalised(root / f)).hexdigest()}  {f.as_posix()}"
        for f in core_files(root)
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--record", action="store_true", help="rewrite the checksum manifest")
    target.add_argument("destination", nargs="?", type=Path, help="another team repository")
    args = parser.parse_args(argv)
    if args.record:
        (ROOT / MANIFEST).write_text(checksums(ROOT), encoding="utf-8")
        print(f"recorded {len(core_files(ROOT))} core files")
        return 0
    destination = args.destination.resolve()
    if not (destination / "pyproject.toml").is_file():
        print(f"{destination} is not a repository", file=sys.stderr)
        return 1
    for part in PARTS:
        shutil.rmtree(destination / part, ignore_errors=True)
        shutil.copytree(
            ROOT / part, destination / part, ignore=shutil.ignore_patterns("__pycache__")
        )
    shutil.copy2(Path(__file__), destination / "scripts" / Path(__file__).name)
    print(f"copied the core to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
