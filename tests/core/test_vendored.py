"""The vendored core must match its recorded checksums (see scripts/sync_core.py)."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_core_matches_its_manifest() -> None:
    spec = importlib.util.spec_from_file_location("sync_core", ROOT / "scripts" / "sync_core.py")
    assert spec is not None and spec.loader is not None
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)
    recorded = (ROOT / sync.MANIFEST).read_text(encoding="utf-8")
    assert sync.checksums(ROOT) == recorded, (
        "src/teamcore or tests/core changed without updating the manifest. Make the change in "
        "every team repository: run `python scripts/sync_core.py --record` here, then "
        "`python scripts/sync_core.py <other repo>` for each of the others."
    )
