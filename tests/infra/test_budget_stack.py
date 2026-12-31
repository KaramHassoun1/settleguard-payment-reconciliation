"""The budget, and the command line of the app that describes all stacks."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.infra.synthesized import ALERT_EMAIL, SynthesizedStacks, names_in

APP = Path(__file__).parents[2] / "infra/cdk/app.py"


def test_the_budget_ignores_credits(budget: SynthesizedStacks) -> None:
    _, properties = budget.only("AWS::Budgets::Budget")
    assert properties["Budget"] == {
        "BudgetName": "settleguard-budget",
        "BudgetType": "COST",
        "TimeUnit": "MONTHLY",
        "BudgetLimit": {"Amount": 10, "Unit": "USD"},
        "CostTypes": {"IncludeCredit": False, "IncludeRefund": False},
    }


def test_the_budget_sends_an_email_at_25_50_and_100_percent(budget: SynthesizedStacks) -> None:
    _, properties = budget.only("AWS::Budgets::Budget")
    assert properties["NotificationsWithSubscribers"] == [
        {
            "Notification": {
                "NotificationType": "ACTUAL",
                "ComparisonOperator": "GREATER_THAN",
                "Threshold": percent,
                "ThresholdType": "PERCENTAGE",
            },
            "Subscribers": [{"SubscriptionType": "EMAIL", "Address": ALERT_EMAIL}],
        }
        for percent in (25, 50, 100)
    ]


def test_the_budget_stack_holds_only_the_budget_and_has_no_tag(budget: SynthesizedStacks) -> None:
    # The check for leftovers looks for the tag, and the budget is meant to stay.
    assert len(budget.template["Resources"]) == 1
    [stack] = budget.artifacts.values()
    assert stack.tags == {}
    assert "ResourceTags" not in names_in(budget.template)


def run_app(output: Path, **context: str) -> subprocess.CompletedProcess[str]:
    """Run app.py as the cdk command does, which passes `-c` options in the environment."""
    environment = {**os.environ, "CDK_OUTDIR": str(output), "CDK_CONTEXT_JSON": json.dumps(context)}
    return subprocess.run(
        [sys.executable, APP],
        cwd=APP.parent,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.mark.parametrize("context", [{}, {"alert_email": ""}], ids=["missing", "empty"])
def test_the_app_without_an_alert_address_says_what_is_missing(
    tmp_path: Path, context: dict[str, str]
) -> None:
    done = run_app(tmp_path, **context)

    assert done.returncode == 1
    assert "alert_email" in done.stderr
    assert "Traceback" not in done.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("amount", ["ten", "0", "-5", "2.50", ""])
def test_the_app_refuses_a_budget_that_is_not_a_whole_amount(tmp_path: Path, amount: str) -> None:
    done = run_app(tmp_path, alert_email=ALERT_EMAIL, monthly_usd=amount)

    assert done.returncode == 1
    assert "monthly_usd" in done.stderr
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("environment", ["prod", "Dev", ""])
def test_the_app_refuses_an_environment_that_it_does_not_know(
    tmp_path: Path, environment: str
) -> None:
    done = run_app(tmp_path, alert_email=ALERT_EMAIL, env=environment)

    assert done.returncode == 1
    assert "env must be one of dev" in done.stderr
    assert "Traceback" not in done.stderr


def test_the_app_describes_the_system_and_the_given_budget(tmp_path: Path) -> None:
    done = run_app(tmp_path, alert_email=ALERT_EMAIL, env="dev", monthly_usd="25")

    assert done.returncode == 0, done.stderr
    assert (tmp_path / "settleguard-dev-storage.template.json").exists()
    template: Any = json.loads((tmp_path / "settleguard-budget.template.json").read_text())
    [budget] = template["Resources"].values()
    assert budget["Properties"]["Budget"]["BudgetLimit"]["Amount"] == 25


@pytest.mark.parametrize("days", ["0", "7.5", "abc", "400", "1_0", ""])
def test_the_app_refuses_waiting_days_that_are_no_number_from_1_to_365(
    tmp_path: Path, days: str
) -> None:
    done = run_app(tmp_path, alert_email=ALERT_EMAIL, waiting_days=days)

    assert done.returncode == 1
    assert "waiting_days" in done.stderr
    assert "Traceback" not in done.stderr
    assert not list(tmp_path.iterdir())


def test_the_app_gives_post_parts_the_waiting_days(tmp_path: Path) -> None:
    done = run_app(tmp_path, alert_email=ALERT_EMAIL, waiting_days="10")

    assert done.returncode == 0, done.stderr
    template: Any = json.loads((tmp_path / "settleguard-dev-post-parts.template.json").read_text())
    [function] = [
        resource["Properties"]
        for resource in template["Resources"].values()
        if resource["Type"] == "AWS::Lambda::Function"
    ]
    assert function["Environment"]["Variables"]["WAITING_DAYS"] == "10"
