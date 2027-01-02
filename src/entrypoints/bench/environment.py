"""Where a run took place."""

from __future__ import annotations

import os
import platform
import subprocess
from dataclasses import dataclass

ENDPOINT_PORT = 18000


@dataclass(frozen=True)
class BenchEnvironment:
    python: str
    machine: str
    cpu_count: int | None
    dynamodb_local: str


def environment() -> BenchEnvironment:
    cpu = _output("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor()
    # The server does not report its version, so ask Docker which image holds the port.
    image = _output("docker", "ps", "--filter", f"publish={ENDPOINT_PORT}", "--format={{.Image}}")
    return BenchEnvironment(
        python=platform.python_version(),
        machine=f"{cpu}, {platform.system()} {platform.release()} {platform.machine()}",
        cpu_count=os.cpu_count(),
        dynamodb_local=image.rpartition(":")[2] or "unknown",
    )


def _output(*command: str) -> str:
    """What the command prints, or nothing if it cannot be run."""
    try:
        done = subprocess.run(  # noqa: S603 - the callers pass fixed commands
            command, capture_output=True, text=True, timeout=10, check=True
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()
