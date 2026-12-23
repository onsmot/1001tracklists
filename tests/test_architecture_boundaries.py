"""Architectural boundary tests (import-linter style) and store transaction tests."""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

from worker.models import PublishedRecord, TrackedRelease
from worker.store import LocalStore

WORKER_ROOT = Path(__file__).resolve().parent.parent / "worker"

# Allowed direct runtime dependencies between top-level modules/packages inside worker/.
ALLOWED_RUNTIME_DEPS: dict[str, set[str]] = {
    "config": set(),
    "models": set(),
    "utils": set(),
    "logging_setup": {"config"},
    "auth": {"models", "utils"},
    "parsing": {"models", "config", "utils"},
    "store": {"config", "models", "utils"},
    "scraping": {"config", "models", "parsing", "utils"},
    "media": {"config", "models", "utils"},
    "search": {"config", "media", "models", "utils"},
    "telegram": {"config", "models", "parsing", "utils"},
    "gha": {"config", "logging_setup", "models", "parsing", "scraping", "utils"},
    "jobs": {"config", "gha", "media", "models", "parsing", "scraping", "search", "store", "telegram", "utils"},
    "http_api": {
        "auth",
        "config",
        "gha",
        "jobs",
        "media",
        "models",
        "parsing",
        "scraping",
        "search",
        "store",
        "telegram",
        "utils",
    },
    "main": {
        "config",
        "gha",
        "http_api",
        "jobs",
        "logging_setup",
        "models",
        "scraping",
        "store",
        "telegram",
        "utils",
    },
}


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _iter_runtime_imports(tree: ast.AST) -> list[ast.ImportFrom | ast.Import]:
    found: list[ast.ImportFrom | ast.Import] = []

    def _visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
            for stmt in node.orelse:
                _visit(stmt)
            return
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            found.append(node)
        for child in ast.iter_child_nodes(node):
            if child is not node:
                _visit(child)

    _visit(tree)
    return found


class ArchitectureBoundariesTests(unittest.TestCase):
    def test_package_dependency_boundaries(self) -> None:
        violations: list[str] = []
        for py_file in sorted(WORKER_ROOT.rglob("*.py")):
            rel = py_file.relative_to(WORKER_ROOT)
            src_pkg = rel.parts[0].removesuffix(".py")
            if src_pkg not in ALLOWED_RUNTIME_DEPS:
                continue
            allowed = ALLOWED_RUNTIME_DEPS[src_pkg] | {src_pkg}
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            pkg_depth = len(rel.parts) - 1

            for node in _iter_runtime_imports(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("worker."):
                            tgt_pkg = alias.name.split(".")[1]
                            if tgt_pkg not in allowed:
                                violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                    continue

                if not node.module:
                    continue
                if node.level > 0:
                    up_levels = node.level - 1
                    if up_levels > pkg_depth:
                        continue
                    base_parts = rel.parts[:-1]
                    resolved_base = base_parts[: len(base_parts) - up_levels]
                    tgt_pkg = resolved_base[0] if resolved_base else node.module.split(".")[0]
                elif node.module.startswith("worker."):
                    tgt_pkg = node.module.split(".")[1]
                else:
                    continue

                if tgt_pkg not in allowed:
                    violations.append(f"{rel}:{node.lineno} -> {tgt_pkg} (via {node.module})")

        self.assertEqual(violations, [], "Architecture boundary violations:\n" + "\n".join(violations))

    def test_no_deep_cross_package_imports(self) -> None:
        deep_imports: list[str] = []
        for py_file in sorted(WORKER_ROOT.rglob("*.py")):
            rel = py_file.relative_to(WORKER_ROOT)
            src_pkg = rel.parts[0].removesuffix(".py")
            pkg_depth = len(rel.parts) - 1
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

            for node in _iter_runtime_imports(tree):
                if not isinstance(node, ast.ImportFrom) or not node.module:
                    continue
                if node.level > 0:
                    up_levels = node.level - 1
                    if up_levels == pkg_depth and "." in node.module:
                        tgt_pkg = node.module.split(".")[0]
                        if tgt_pkg != src_pkg:
                            deep_imports.append(f"{rel}:{node.lineno} imports ..{node.module}")
                elif node.module.startswith("worker.") and node.module.count(".") >= 2:
                    tgt_pkg = node.module.split(".")[1]
                    if tgt_pkg != src_pkg:
                        deep_imports.append(f"{rel}:{node.lineno} imports {node.module}")

        self.assertEqual(deep_imports, [], "Use package __init__.py public API instead:\n" + "\n".join(deep_imports))


class StoreTransactionTests(unittest.TestCase):
    def test_transaction_rollback_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=tmp)
            try:
                rec = PublishedRecord(
                    id="job_1",
                    tracklist_id="tl_tx_1",
                    tracklist_url="https://www.1001tracklists.com/tracklist/tl_tx_1/test.html",
                    title="Test Set",
                    performer="DJ Test",
                    genres="House",
                    artwork_url="",
                    format="mp3",
                    bitrate_kbps=0,
                    file_size_bytes=0,
                    duration_seconds=0,
                    track_count=0,
                    source_platform="none",
                    published_at="2026-12-23T00:00:00Z",
                )
                tracked = TrackedRelease(
                    tracklist_id="tl_tx_1",
                    url=rec.tracklist_url,
                    title=rec.title,
                    performer=rec.performer,
                    artwork_url="",
                    has_audio=False,
                    has_timecodes=False,
                    updated_at="2026-12-23T00:00:00Z",
                )

                with self.assertRaises(RuntimeError):
                    with store.transaction():
                        store.save_history_record(rec)
                        store.mark_tracklist_seen("tl_tx_1", rec.tracklist_url, rec.title, status="published")
                        store.save_tracked_release(tracked)
                        raise RuntimeError("simulated crash before commit")

                self.assertFalse(store.has_history_record("tl_tx_1"))
                self.assertFalse(store.is_tracklist_seen_or_handled("tl_tx_1"))
                self.assertEqual(store.get_tracked_releases(), [])

                with store.transaction():
                    with store.transaction():
                        store.save_history_record(rec)
                        store.mark_tracklist_seen("tl_tx_1", rec.tracklist_url, rec.title, status="published")
                    store.save_tracked_release(tracked)

                self.assertTrue(store.has_history_record("tl_tx_1"))
                self.assertTrue(store.is_tracklist_seen_or_handled("tl_tx_1"))
                self.assertEqual(len(store.get_tracked_releases()), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
