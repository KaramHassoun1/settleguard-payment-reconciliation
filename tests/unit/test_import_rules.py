"""The import rules hold, and the domain does no I/O."""

import ast
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
DOMAIN = ROOT / "src" / "domain"

# All that the domain may import besides itself. Nothing here reads or writes outside the process.
# A list of what is allowed also refuses a library that nobody has thought of.
ALLOWED = {
    "collections",
    "collections.abc",
    "concurrent.futures",
    "dataclasses",
    "datetime",
    "enum",
    "hashlib",
    "itertools",
    "json",
    "re",
    "typing",
}
# These need no import.
FORBIDDEN_CALLS = {"__import__", "input", "open", "print"}


def test_lint_imports_passes() -> None:
    command = [str(Path(sys.executable).with_name("lint-imports")), "--no-cache", "--no-logo"]

    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=15)

    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize(
    "path", sorted(DOMAIN.rglob("*.py")), ids=lambda path: str(path.relative_to(DOMAIN))
)
def test_the_domain_does_no_io(path: Path) -> None:
    assert list(_io_in(path.read_text())) == []


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("import json\nfrom domain.models.fact import Fact", []),
        ("import urllib.request", ["line 1: urllib.request"]),
        ("import json, os", ["line 1: os"]),
        ("from pathlib import Path", ["line 1: pathlib"]),
        ("def read():\n    import socket", ["line 2: socket"]),
        ("text = open('file').read()", ["line 1: open"]),
        ("domains = 1\nimport domains", ["line 2: domains"]),
    ],
)
def test_io_is_found(code: str, found: list[str]) -> None:
    assert list(_io_in(code)) == found


def _io_in(code: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(code)):
        match node:
            case ast.Import():
                names = [alias.name for alias in node.names]
            case ast.ImportFrom():
                names = [node.module or "."]
            case ast.Name(id=name) if name in FORBIDDEN_CALLS:
                yield f"line {node.lineno}: {name}"
                continue
            case _:
                continue
        for name in names:
            if name not in ALLOWED and name.split(".")[0] != "domain":
                yield f"line {node.lineno}: {name}"
