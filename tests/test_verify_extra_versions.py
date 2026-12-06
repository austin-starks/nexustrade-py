"""Tests for Python 3.10 compatibility in scripts/verify_extra_versions.py."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

SDK_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SDK_ROOT / "scripts" / "verify_extra_versions.py"
PYPROJECT_PATH = SDK_ROOT / "pyproject.toml"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("verify_extra_versions", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VerifyExtraVersionsTests(unittest.TestCase):
    def test_fallback_parser_matches_pyproject_optional_dependencies(self) -> None:
        module = _load_script_module()
        fallback = module._parse_optional_dependencies_fallback(
            PYPROJECT_PATH.read_text(encoding="utf-8")
        )
        self.assertEqual(sorted(fallback.keys()), ["compute", "documents", "stats"])
        for extra, reqs in fallback.items():
            self.assertTrue(reqs, f"{extra} extra should not be empty")
            for req in reqs:
                self.assertRegex(req, r"^[A-Za-z0-9_.-]+==[^;\s]+$")

        if sys.version_info >= (3, 11):
            import tomllib

            expected = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))[
                "project"
            ]["optional-dependencies"]
            self.assertEqual(fallback, expected)

    def test_load_optional_dependencies_succeeds_without_tomllib(self) -> None:
        module = _load_script_module()
        original = module._tomllib
        try:
            module._tomllib = None
            loaded = module._load_optional_dependencies(PYPROJECT_PATH)
        finally:
            module._tomllib = original
        self.assertIn("stats", loaded)
        self.assertIn("documents", loaded)
        self.assertIn("compute", loaded)


if __name__ == "__main__":
    unittest.main()
