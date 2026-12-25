"""Architectural boundary tests (import-linter style) and store transaction tests."""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

from backend.core import PublishedRecord, TrackedRelease
from backend.storage import LocalStore

BACKEND_ROOT = Path(__file__).resolve().parent.parent

# Allowed direct runtime dependencies between top-level packages inside backend/.
ALLOWED_TOP_LEVEL_DEPS: dict[str, set[str]] = {
    "core": set(),
    "storage": {"core"},
    "observability": {"core", "modules"},
    "modules": {"core", "storage"},
    "api": {"core", "storage", "observability", "modules"},
    "main": {"core", "storage", "api", "modules"},
}

# Allowed direct runtime dependencies between domain modules inside backend/modules/.
ALLOWED_MODULE_DEPS: dict[str, set[str]] = {
    "catalog": set(),
    "audio": set(),
    "delivery": {"catalog"},
    "pipeline": {"catalog", "audio", "delivery"},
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


def _resolve_target_parts(rel: Path, node: ast.ImportFrom) -> list[str] | None:
    if node.level > 0:
        pkg_parts = list(rel.parts[:-1])
        up_levels = node.level - 1
        if up_levels > len(pkg_parts):
            return None
        base = pkg_parts[: len(pkg_parts) - up_levels]
        return base + (node.module.split(".") if node.module else [])
    if node.module and node.module.startswith("backend."):
        return node.module.split(".")[1:]
    return None


class ArchitectureBoundariesTests(unittest.TestCase):
    def test_package_dependency_boundaries(self) -> None:
        violations: list[str] = []
        for py_file in sorted(BACKEND_ROOT.rglob("*.py")):
            rel = py_file.relative_to(BACKEND_ROOT)
            src_top = rel.parts[0].removesuffix(".py")
            if src_top not in ALLOWED_TOP_LEVEL_DEPS:
                continue
            allowed_top = ALLOWED_TOP_LEVEL_DEPS[src_top] | {src_top}
            src_mod = (
                rel.parts[1].removesuffix(".py")
                if src_top == "modules" and len(rel.parts) > 1
                else None
            )
            allowed_mods = (
                (ALLOWED_MODULE_DEPS[src_mod] | {src_mod})
                if src_mod in ALLOWED_MODULE_DEPS
                else None
            )

            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in _iter_runtime_imports(tree):
                target_lists: list[list[str]] = []
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("backend."):
                            target_lists.append(alias.name.split(".")[1:])
                else:
                    resolved = _resolve_target_parts(rel, node)
                    if resolved:
                        target_lists.append(resolved)

                for tgt_parts in target_lists:
                    tgt_top = tgt_parts[0]
                    if tgt_top not in allowed_top:
                        violations.append(
                            f"{rel}:{node.lineno} -> {'.'.join(tgt_parts)}"
                        )
                        continue
                    if (
                        src_top == "modules"
                        and tgt_top == "modules"
                        and allowed_mods is not None
                        and len(tgt_parts) >= 2
                        and tgt_parts[1] not in allowed_mods
                    ):
                        violations.append(
                            f"{rel}:{node.lineno} -> modules.{tgt_parts[1]} (disallowed module edge)"
                        )

        self.assertEqual(
            violations,
            [],
            "Architecture boundary violations:\n" + "\n".join(violations),
        )

    def test_no_deep_cross_package_imports(self) -> None:
        deep_imports: list[str] = []
        for py_file in sorted(BACKEND_ROOT.rglob("*.py")):
            rel = py_file.relative_to(BACKEND_ROOT)
            src_top = rel.parts[0].removesuffix(".py")
            if src_top == "tests":
                continue
            src_mod = (
                rel.parts[1].removesuffix(".py")
                if src_top == "modules" and len(rel.parts) > 1
                else None
            )
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

            for node in _iter_runtime_imports(tree):
                target_lists: list[list[str]] = []
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("backend."):
                            target_lists.append(alias.name.split(".")[1:])
                else:
                    tgt_parts = _resolve_target_parts(rel, node)
                    if tgt_parts:
                        target_lists.append(tgt_parts)
                for tgt_parts in target_lists:
                    tgt_top = tgt_parts[0]
                    if tgt_top != src_top:
                        if tgt_top == "modules":
                            if len(tgt_parts) > 2:
                                deep_imports.append(
                                    f"{rel}:{node.lineno} imports backend.{'.'.join(tgt_parts)}"
                                )
                        elif len(tgt_parts) > 1:
                            deep_imports.append(
                                f"{rel}:{node.lineno} imports backend.{'.'.join(tgt_parts)}"
                            )
                    elif (
                        src_top == "modules"
                        and src_mod
                        and len(tgt_parts) >= 2
                        and tgt_parts[1] != src_mod
                        and len(tgt_parts) > 2
                    ):
                        deep_imports.append(
                            f"{rel}:{node.lineno} imports backend.{'.'.join(tgt_parts)}"
                        )

            for call in ast.walk(tree):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "import_module"
                    and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, str)
                    and call.args[0].value.startswith("backend.")
                ):
                    deep_imports.append(
                        f"{rel}:{call.lineno} dynamic import_module({call.args[0].value!r})"
                    )

        self.assertEqual(
            deep_imports,
            [],
            "Use package __init__.py public API instead:\n" + "\n".join(deep_imports),
        )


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
                        store.mark_tracklist_seen(
                            "tl_tx_1", rec.tracklist_url, rec.title, status="published"
                        )
                        store.save_tracked_release(tracked)
                        raise RuntimeError("simulated crash before commit")

                self.assertFalse(store.has_history_record("tl_tx_1"))
                self.assertFalse(store.is_tracklist_seen_or_handled("tl_tx_1"))
                self.assertEqual(store.get_tracked_releases(), [])

                with store.transaction():
                    with store.transaction():
                        store.save_history_record(rec)
                        store.mark_tracklist_seen(
                            "tl_tx_1", rec.tracklist_url, rec.title, status="published"
                        )
                    store.save_tracked_release(tracked)

                self.assertTrue(store.has_history_record("tl_tx_1"))
                self.assertTrue(store.is_tracklist_seen_or_handled("tl_tx_1"))
                self.assertEqual(len(store.get_tracked_releases()), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
