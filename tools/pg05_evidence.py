"""Replay a versioned PG-05 evidence manifest against a Git commit and the checkout."""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile

if __package__:
    from .run_tests import PROJECT_ROOT, prepend_runtime_path
else:
    from run_tests import PROJECT_ROOT, prepend_runtime_path


def definitions(root: Path, files: set[str]) -> tuple[dict, list[str]]:
    nodes = {}
    imports = []
    for file in sorted(files):
        path = root / file
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"outside source tree: {file}")
        if not path.exists():  # new or retired module; exact coverage checked below
            continue
        tree = ast.parse(path.read_bytes(), filename=file)
        for index, node in enumerate(tree.body):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.append(f"{file}: {ast.unparse(node)}")
                continue
            if index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = node.name
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                name = node.target.id
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
            else:
                raise ValueError(f"unclassified statement: {file}:{node.lineno}")
            key = f"{file}:{name}"
            if key in nodes:
                raise ValueError(f"duplicate definition: {key}")
            nodes[key] = node
    return nodes, imports


def digest(node: ast.AST, name: str) -> str:
    # Only the declared binding can be renamed. Never normalize body references.
    if isinstance(node, ast.Assign):
        node.targets[0].id = name
    elif isinstance(node, ast.AnnAssign):
        node.target.id = name
    else:
        node.name = name
    return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()


def compare_ast(before: Path, after: Path, mapping: dict, deleted: dict) -> None:
    if not mapping or set(mapping) & set(deleted) or len(set(mapping.values())) != len(mapping):
        raise ValueError("expected a non-empty one-to-one definition map")
    files = {key.rsplit(":", 1)[0] for key in (*mapping, *mapping.values(), *deleted)}
    old, left = definitions(before, files)
    new, right = definitions(after, files)
    for line in difflib.unified_diff(left, right, 'imports.before', 'imports.after', lineterm=''):
        print(line)
    for side, actual, expected in (("before", set(old), set(mapping) | set(deleted)),
                                   ("after", set(new), set(mapping.values()))):
        if actual != expected:
            raise ValueError(f"{side}: unclassified={sorted(actual-expected)} missing={sorted(expected-actual)}")
    for key, reason in deleted.items():
        if key in new or not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"invalid deletion: {key}")
        print(f"deleted {key}: {reason}")
    for source, target in mapping.items():
        name = source.rsplit(":", 1)[1]
        a, b = digest(old[source], name), digest(new[target], name)
        print(f"{source} -> {target} {a} {b}")
        if a != b:
            raise ValueError(f"AST diff: {source} -> {target}")


def snapshot(root: Path, task: dict) -> dict:
    environment = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="1", MPLBACKEND="Agg")
    prepend_runtime_path(environment, Path(sys.executable).resolve().parent)
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).with_name("pg05_probe.py"))],
        cwd=root, env=environment, input=json.dumps(task).encode(), capture_output=True,
    )
    if result.returncode:
        raise ValueError(f"probe failed ({result.returncode}): {result.stderr.decode(errors='replace')}")
    return json.loads(result.stdout)


def verify(before: Path, after: Path, manifest: dict) -> None:
    if manifest.keys() - {"version", "baseline", "mapping", "deleted", "renders", "assertions"}:
        raise ValueError("unknown manifest field")
    if "mapping" in manifest or "deleted" in manifest:
        compare_ast(before, after, manifest.get("mapping"), manifest.get("deleted", {}))
    cases = manifest.get("renders", [])
    if "renders" in manifest:
        if not isinstance(cases, list) or not cases or len({c['name'] for c in cases}) != len(cases):
            raise ValueError("expected distinct render cases")
        left = snapshot(before, {"cases": cases, "side": "before"})
        right = snapshot(after, {"cases": cases, "side": "after"})
        for case in cases:
            name = case["name"]
            print(f"{name}: before={left[name]} after={right[name]}")
            if left[name] != right[name]:
                raise ValueError(f"pixel or geometry diff: {name}")
    assertions = manifest["assertions"]
    if not isinstance(assertions, list) or not assertions:
        raise ValueError("at least one countercheck required")
    for assertion in assertions:
        # A fresh interpreter per check keeps import-closure observations independent.
        snapshot(after, {"assertion": assertion})
        print(f"ok: {assertion}")


def unique_object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def run_manifest(path: Path) -> None:
    manifest = json.loads(path.read_bytes(), object_pairs_hook=unique_object)
    commit = manifest["baseline"]
    if manifest["version"] != 1 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("expected version 1 and a full Git commit SHA")
    print(f"baseline={commit} manifest={path} python={sys.version}", flush=True)
    with tempfile.TemporaryDirectory(prefix="pg05-") as folder:
        archive = Path(folder) / "baseline.zip"
        before = Path(folder) / "tree"
        subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), commit,
                        "--", ".", ":!docs", ":!test_results", ":!artifacts"], cwd=PROJECT_ROOT, check=True)
        with ZipFile(archive) as source:
            source.extractall(before)
        verify(before, PROJECT_ROOT, manifest)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        run_manifest(args.manifest)
    except (OSError, ValueError, TypeError, KeyError, SyntaxError, subprocess.CalledProcessError) as error:
        print(f"evidence failed: {error}", file=sys.stderr)
        return 1
    print("evidence OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
