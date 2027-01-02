"""The commands start as modules. What they do is tested elsewhere."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("command", ["handlers.aws_check", "handlers.bench"])
def test_a_command_starts_and_says_how_it_is_used(command: str) -> None:
    done = subprocess.run(
        [sys.executable, "-m", command, "--help"], capture_output=True, text=True, timeout=15
    )

    assert done.returncode == 0
    assert done.stdout.startswith(f"usage: python -m {command} ")
