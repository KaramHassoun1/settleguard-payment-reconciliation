"""Every package in src is built, measured and held to the import rules.

The packages have no parent package, so lint-imports cannot notice one that is missing from its
layers.
"""

import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[2]
PACKAGES = sorted(path.parent.name for path in (ROOT / "src").glob("*/__init__.py"))


@pytest.fixture(scope="module")
def tools() -> Any:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]


def test_src_holds_nothing_but_packages() -> None:
    names = [path.name for path in (ROOT / "src").iterdir()]
    # Hidden files come from the system, such as .DS_Store, and Python leaves __pycache__.
    assert sorted(name for name in names if not name.startswith((".", "__"))) == PACKAGES


def test_every_package_is_built_and_measured(tools: Any) -> None:
    assert sorted(tools["uv"]["build-backend"]["module-name"]) == PACKAGES
    assert sorted(tools["coverage"]["run"]["source"]) == PACKAGES


def test_every_package_has_a_layer(tools: Any) -> None:
    rules = tools["importlinter"]
    # The layers of the packages. A contract with containers orders the modules within a package.
    [contract] = [
        rule for rule in rules["contracts"] if rule["type"] == "layers" and "containers" not in rule
    ]
    layers = [name.strip() for layer in contract["layers"] for name in layer.split("|")]

    assert sorted(rules["root_packages"]) == PACKAGES
    assert sorted(layers) == PACKAGES
