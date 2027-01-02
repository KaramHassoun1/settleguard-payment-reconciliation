"""An install without the dev tools must still be able to start."""

import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).parents[2] / "src"

# Type stubs that only the dev dependency group installs. None in sys.modules makes an import fail.
IMPORT_EVERYTHING_WITHOUT_DEV_PACKAGES = """
import importlib, pkgutil, sys

services = "cloudformation cloudwatch dynamodb logs resourcegroupstaggingapi s3 sqs"
for service in services.split():
    sys.modules[f"mypy_boto3_{service}"] = None

modules = [module.name for module in pkgutil.walk_packages([sys.argv[1]])]
for function in ("split_files", "record_events", "post_parts"):
    assert f"entrypoints.lambdas.{function}.{function}" in modules
for module in modules:
    importlib.import_module(module)
"""


def test_every_module_imports_without_dev_packages() -> None:
    command = [sys.executable, "-c", IMPORT_EVERYTHING_WITHOUT_DEV_PACKAGES, str(SRC)]

    done = subprocess.run(command, capture_output=True, text=True, timeout=15)

    assert done.returncode == 0, done.stderr
