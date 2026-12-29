"""Compile project Python sources without writing bytecode files."""

import os
import sys
from pathlib import Path


def python_sources(root: Path):
    """Prune local output and environment trees before walking; keep nested source packages."""
    root = Path(root).resolve()
    excluded = {
        root / "artifacts",
        root / "test_results",
        root / "runs",
        root / ".git",
        root / ".venv",
        root / "venv",
    }
    for directory, names, files in os.walk(root):
        current = Path(directory)
        names[:] = [
            name for name in names
            if name != "__pycache__" and current / name not in excluded
        ]
        for name in files:
            source = current / name
            if source.match("*.py"):
                yield source


def main(root: Path) -> None:
    for path in python_sources(root):
        compile(path.read_text(encoding="utf-8-sig"), str(path), "exec")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
