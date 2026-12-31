from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.infra.synthesized import ALERT_EMAIL, SynthesizedStacks

if TYPE_CHECKING:
    from aws_cdk.cx_api import CloudAssembly


@pytest.fixture(scope="session")
def assembly(tmp_path_factory: pytest.TempPathFactory) -> CloudAssembly:
    """What app.py describes, synthesized once."""
    # Imported here, because this starts Node, which a run without these tests does not need.
    import aws_cdk as cdk

    from app import describe

    app = cdk.App(
        context={"alert_email": ALERT_EMAIL}, outdir=str(tmp_path_factory.mktemp("cdk.out"))
    )
    describe(app)
    return app.synth()


@pytest.fixture(scope="session")
def system(assembly: CloudAssembly) -> SynthesizedStacks:
    """Every stack but the budget."""
    return SynthesizedStacks(s for s in assembly.stacks if s.stack_name != "settleguard-budget")


@pytest.fixture(scope="session")
def budget(assembly: CloudAssembly) -> SynthesizedStacks:
    return SynthesizedStacks([assembly.get_stack_by_name("settleguard-budget")])
