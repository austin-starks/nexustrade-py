"""Fail when installed direct dependencies differ from one pyproject extra."""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import re
import sys
from pathlib import Path
from typing import Any


def _import_toml_loader() -> Any:
    for module_name in ("tomllib", "tomli"):
        try:
            return importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
    return None


_tomllib: Any = _import_toml_loader()

_PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^;\s]+)$")
_TABLE_HEADER = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_KEY_LIST_START = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=\s*\[(.*)$")


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted TOML `#` comment from one line."""
    in_quote: str | None = None
    escaped = False
    for index, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#":
            return line[:index]
    return line


def _parse_optional_dependencies_fallback(text: str) -> dict[str, list[str]]:
    """Minimal Python 3.10 fallback for `[project.optional-dependencies]`."""
    in_section = False
    optional_deps: dict[str, list[str]] = {}
    current_key: str | None = None
    buffer: list[str] = []

    for raw_line in text.splitlines():
        header = _TABLE_HEADER.match(raw_line)
        if header is not None and current_key is None:
            in_section = header.group(1).strip() == "project.optional-dependencies"
            continue
        if not in_section:
            continue

        stripped = _strip_toml_comment(raw_line).strip()
        if not stripped:
            continue

        if current_key is None:
            match = _KEY_LIST_START.match(stripped)
            if match is None:
                continue
            key, rest = match.groups()
            current_key = key
            buffer = ["[" + rest]
        else:
            buffer.append(stripped)

        if buffer[-1].rstrip().endswith("]"):
            parsed: Any = ast.literal_eval(" ".join(buffer))
            if not isinstance(parsed, list) or not all(
                isinstance(item, str) for item in parsed
            ):
                raise ValueError(
                    f"optional dependency {current_key!r} is not a list of strings"
                )
            optional_deps[current_key] = parsed
            current_key = None
            buffer = []

    if current_key is not None:
        raise ValueError(f"unterminated dependency list for {current_key!r}")
    return optional_deps


def _load_optional_dependencies(pyproject: Path) -> dict[str, Any]:
    text = pyproject.read_text(encoding="utf-8")
    if _tomllib is not None:
        project = _tomllib.loads(text)["project"]
        optional = project.get("optional-dependencies", {})
        return optional if isinstance(optional, dict) else {}
    return _parse_optional_dependencies_fallback(text)


def main() -> int:
    if len(sys.argv) != 3:
        print(
            "usage: verify_extra_versions.py <pyproject.toml> <extra>",
            file=sys.stderr,
        )
        return 2
    pyproject = Path(sys.argv[1])
    extra = sys.argv[2]
    requirements = _load_optional_dependencies(pyproject).get(extra)
    if not isinstance(requirements, list) or not requirements:
        print(f"unknown or empty extra: {extra!r}", file=sys.stderr)
        return 2
    mismatches: list[str] = []
    for requirement in requirements:
        match = _PIN.fullmatch(requirement)
        if match is None:
            mismatches.append(f"{requirement!r} is not an exact pin")
            continue
        package, expected = match.groups()
        try:
            installed = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            mismatches.append(f"{package} is not installed (expected {expected})")
            continue
        if installed != expected:
            mismatches.append(f"{package}=={installed} (expected {expected})")
    if mismatches:
        print("extra version mismatch:", file=sys.stderr)
        for mismatch in mismatches:
            print(f"- {mismatch}", file=sys.stderr)
        return 1
    print(f"installed [{extra}] versions match {pyproject}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
