import ast
import logging
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.api.routes import _parse_int_query
from backend.core import (
    GENRE_OPTIONS,
    configure_logging,
    env_bool,
    env_int,
    env_str,
    parse_bool,
)

ROOT = Path(__file__).resolve().parent.parent.parent


class ContractTests(unittest.TestCase):
    def test_genre_options_match_shared_types(self) -> None:
        ts_source = (ROOT / "contracts" / "types.ts").read_text(encoding="utf-8")
        block_match = re.search(
            r"export const GENRE_OPTIONS\s*:\s*GenreOption\[\]\s*=\s*\[(.*?)\];",
            ts_source,
            re.DOTALL,
        )
        self.assertIsNotNone(
            block_match, "GENRE_OPTIONS block not found in contracts/types.ts"
        )
        ts_entries = [
            {"slug": m.group(1), "label": m.group(2)}
            for m in re.finditer(
                r"""\{\s*slug:\s*['"]([^'"]*)['"]\s*,\s*label:\s*['"]([^'"]*)['"]\s*\}""",
                block_match.group(1),
            )
        ]
        self.assertEqual(ts_entries, GENRE_OPTIONS)

    def test_config_helpers(self) -> None:
        for truthy in ("1", "true", "TRUE", " yes ", "on", True):
            self.assertTrue(parse_bool(truthy))
        for falsy in ("0", "false", "no", "off", "", None, False):
            self.assertFalse(parse_bool(falsy))

        with patch.dict(
            os.environ, {"TEST_STR": "  abc  ", "TEST_EMPTY": "   "}, clear=False
        ):
            self.assertEqual(env_str("TEST_STR", "def"), "abc")
            self.assertEqual(env_str("TEST_EMPTY", "def"), "def")
            self.assertEqual(env_str("TEST_MISSING_XYZ", "def"), "def")

        with patch.dict(
            os.environ, {"TEST_BOOL_ON": "yes", "TEST_BOOL_OFF": "0"}, clear=False
        ):
            self.assertTrue(env_bool("TEST_BOOL_ON", False))
            self.assertFalse(env_bool("TEST_BOOL_OFF", True))
            self.assertTrue(env_bool("TEST_BOOL_MISSING_XYZ", True))

        with patch.dict(
            os.environ, {"TEST_INT_OK": "42", "TEST_INT_BAD": "oops"}, clear=False
        ):
            self.assertEqual(env_int("TEST_INT_OK", 10), 42)
            self.assertEqual(env_int("TEST_INT_BAD", 10), 10)
            self.assertEqual(env_int("TEST_INT_OK", 10, lo=50), 50)
            self.assertEqual(env_int("TEST_INT_OK", 10, hi=20), 20)

    def test_configure_logging_is_idempotent(self) -> None:
        root_logger = logging.getLogger()
        original_handlers = list(root_logger.handlers)
        original_level = root_logger.level
        try:
            root_logger.handlers.clear()
            configure_logging("INFO")
            first_count = len(root_logger.handlers)
            configure_logging("DEBUG")
            second_count = len(root_logger.handlers)
            self.assertEqual(first_count, 1)
            self.assertEqual(second_count, 1)
            self.assertEqual(root_logger.level, logging.DEBUG)
        finally:
            root_logger.handlers[:] = original_handlers
            root_logger.setLevel(original_level)

    def test_parse_int_query(self) -> None:
        self.assertEqual(_parse_int_query({"limit": ["15"]}, "limit", 10), 15)
        self.assertEqual(_parse_int_query({"limit": ["bad"]}, "limit", 10), 10)
        self.assertEqual(_parse_int_query({}, "limit", 10), 10)

    def test_no_silent_except_exception_pass_in_worker(self) -> None:
        offenders: list[str] = []
        for path in sorted((ROOT / "backend").rglob("*.py")):
            if "tests" in path.relative_to(ROOT / "backend").parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                is_broad = node.type is None or (
                    isinstance(node.type, ast.Name)
                    and node.type.id in {"Exception", "BaseException"}
                )
                if (
                    is_broad
                    and len(node.body) == 1
                    and isinstance(node.body[0], ast.Pass)
                ):
                    rel = path.relative_to(ROOT)
                    offenders.append(f"{rel}:{node.lineno}")
        self.assertEqual(
            offenders, [], f"Silent broad except...pass found: {offenders}"
        )


if __name__ == "__main__":
    unittest.main()
