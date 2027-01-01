"""Describes the stacks to the cdk command, which passes the options given with `-c`."""

import sys

import aws_cdk as cdk

from entrypoints.lambdas import settings
from settleguard_infra.budget import BudgetStack
from settleguard_infra.system import ENVIRONMENTS, add_system


def describe(app: cdk.App) -> None:
    """Add the budget and the stacks of one environment.

    Exits with a message if an option is missing or makes no sense.
    """
    alert_email = app.node.try_get_context("alert_email")
    if not alert_email:
        sys.exit("The address for alerts is missing. Add -c alert_email=<address>")
    environment = app.node.try_get_context("env")
    if environment is None:
        environment = ENVIRONMENTS[0]
    if environment not in ENVIRONMENTS:
        sys.exit(f"env must be one of {', '.join(ENVIRONMENTS)}, not {environment!r}")
    monthly_usd = app.node.try_get_context("monthly_usd")
    # Left out, the budget has the amount that BudgetStack sets.
    amount = {} if monthly_usd is None else {"monthly_usd": _whole_dollars(monthly_usd)}
    days = app.node.try_get_context("waiting_days")
    waiting = {} if days is None else {"waiting_days": _waiting_days(days)}

    add_system(app, environment, alert_email=alert_email, **waiting)
    # One for the whole account, whatever environments it holds.
    BudgetStack(app, "settleguard-budget", alert_email=alert_email, **amount)


def _waiting_days(value: object) -> int:
    # The rule of the function that reads the setting, so that it can read what it gets.
    try:
        return settings.parse_waiting_days(str(value))
    except ValueError as error:
        sys.exit(str(error))


def _whole_dollars(value: object) -> int:
    text = str(value)
    if not (text.isdecimal() and int(text) > 0):
        sys.exit(f"monthly_usd must be a whole number of dollars above zero, not {text!r}")
    return int(text)


if __name__ == "__main__":
    app = cdk.App()
    describe(app)
    app.synth()
