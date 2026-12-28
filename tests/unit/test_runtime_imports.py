"""An install without the dev tools must still be able to start."""

import subprocess
import sys

# Type stubs that only the dev dependency group installs. None in sys.modules makes an import fail.
IMPORT_EVERYTHING_WITHOUT_DEV_PACKAGES = """
import importlib, pkgutil, sys

services = "cloudformation cloudwatch dynamodb logs resourcegroupstaggingapi s3 sqs"
for service in services.split():
    sys.modules[f"mypy_boto3_{service}"] = None
import settleguard

for module in pkgutil.walk_packages(settleguard.__path__, "settleguard."):
    importlib.import_module(module.name)
"""


def test_every_module_imports_without_dev_packages() -> None:
    command = [sys.executable, "-c", IMPORT_EVERYTHING_WITHOUT_DEV_PACKAGES]

    done = subprocess.run(command, capture_output=True, text=True, timeout=15)

    assert done.returncode == 0, done.stderr
