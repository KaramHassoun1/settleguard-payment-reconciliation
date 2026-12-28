"""Describes the stacks to the cdk command, which passes the options given with `-c`."""

import sys

import aws_cdk as cdk

from settleguard_infra.budget import BudgetStack
from settleguard_infra.system import SystemStack


def describe(app: cdk.App) -> None:
    """Add both stacks. Exits with a message if an option is missing or makes no sense."""
    alert_email = app.node.try_get_context("alert_email")
    if not alert_email:
        sys.exit("The address for alerts is missing. Add -c alert_email=<address>")
    monthly_usd = app.node.try_get_context("monthly_usd")
    # Left out, the budget has the amount that BudgetStack sets.
    amount = {} if monthly_usd is None else {"monthly_usd": _whole_dollars(monthly_usd)}

    SystemStack(app, "SettleGuard", alert_email=alert_email)
    BudgetStack(app, "SettleGuardBudget", alert_email=alert_email, **amount)


def _whole_dollars(value: object) -> int:
    text = str(value)
    if not (text.isdecimal() and int(text) > 0):
        sys.exit(f"monthly_usd must be a whole number of dollars above zero, not {text!r}")
    return int(text)


if __name__ == "__main__":
    app = cdk.App()
    describe(app)
    app.synth()
