"""An email when the account spends more than expected. It is a warning, not a limit."""

import aws_cdk as cdk
from aws_cdk import aws_budgets as budgets
from constructs import Construct

_PERCENTAGES = (25, 50, 100)


class BudgetStack(cdk.Stack):
    """A stack of its own, so that it outlives the system. It has no tag, as it is no leftover."""

    def __init__(
        self, scope: Construct, id: str, *, alert_email: str, monthly_usd: int = 10
    ) -> None:
        super().__init__(scope, id)
        budgets.CfnBudget(
            self,
            "Monthly",
            budget=budgets.CfnBudget.BudgetDataProperty(
                budget_name=id,
                budget_type="COST",
                time_unit="MONTHLY",
                budget_limit=budgets.CfnBudget.SpendProperty(amount=monthly_usd, unit="USD"),
                # The free credits of a new account would otherwise hide what is spent.
                cost_types=budgets.CfnBudget.CostTypesProperty(
                    include_credit=False, include_refund=False
                ),
            ),
            notifications_with_subscribers=[
                budgets.CfnBudget.NotificationWithSubscribersProperty(
                    notification=budgets.CfnBudget.NotificationProperty(
                        notification_type="ACTUAL",
                        comparison_operator="GREATER_THAN",
                        threshold=percentage,
                        threshold_type="PERCENTAGE",
                    ),
                    subscribers=[
                        budgets.CfnBudget.SubscriberProperty(
                            subscription_type="EMAIL", address=alert_email
                        )
                    ],
                )
                for percentage in _PERCENTAGES
            ],
        )
