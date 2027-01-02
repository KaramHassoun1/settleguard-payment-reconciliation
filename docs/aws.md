# Running SettleGuard on AWS

The stacks ran on AWS on 2026-12-31, in `eu-north-1`, and passed the check with 1,000 and with
200,000 rows. The [results](benchmarks/milestone-2.md#results-on-aws) show times, conflicts,
throttling and cost. Costs, times and rates on this page are estimates unless they say otherwise.

Those runs were made before [late payments](#late-payments). The daily schedule, the limited right
to delete and the late payouts of the check have not run on AWS.

Deploying is the decision of the project owner, and so is every step of the first run. Nothing in
the tests or in CI deploys.

- [What it creates](#what-it-creates)
- [Late payments](#late-payments)
- [What it costs](#what-it-costs)
- [Before you start](#before-you-start)
- [First run](#first-run)
- [Upload your own file](#upload-your-own-file)
- [Dead letters](#dead-letters)
- [How long things take](#how-long-things-take)
- [What stays after teardown](#what-stays-after-teardown)
- [If something goes wrong](#if-something-goes-wrong)

## What it creates

The AWS CDK is a tool that turns code into CloudFormation stacks. A stack is a group of AWS
resources that is created and deleted as one. The code is in `infra/cdk`:

| Stack | Holds |
|---|---|
| `settleguard-dev-alerts` | An SNS topic that emails the alarms |
| `settleguard-dev-storage` | One DynamoDB table with an index |
| `settleguard-dev-post-parts`, `settleguard-dev-record-events`, `settleguard-dev-split-files` | One Lambda function each, with its SQS queue, a dead-letter queue, an alarm and a log. The last one also has the S3 bucket for files, and a function of the CDK that empties it when the stack is deleted |
| `settleguard-budget` | A monthly budget that sends an email when the account spends more than expected. In `eu-north-1` a command makes the budget instead, see [step 2](#2-set-up-the-budget) |

`settleguard-dev-record-events` also holds a schedule, `settleguard-dev-daily-message`, with a role
that may only send to its events queue and that queue's dead-letter queue.

A dead-letter queue holds messages that could not be processed. The [README](../README.md#on-aws)
shows how the parts work together, and the page about the
[architecture](architecture.md#stacks-on-aws) says why they are divided like this.

The first five are the system. All names in it start with `settleguard-` and the environment. `dev`
is the only one so far, and the commands below use it. `"settleguard-dev-*"` stands for all five
stacks: keep the quotation marks, or the terminal looks for files with such names.

## Late payments

A captured payment without a row waits for it. At 06:00 UTC the schedule sends a day message to the
events queue. `record-events` stores the date and sends 16 messages to the parts queue, one for each
section of the waiting list. `post-parts` then flags the payments whose window is dated 7 days or
more before that day. A row that comes later still settles the payment.

**How long a payment waits** is a setting, from 1 to 365 days. For another number than 7, add
`-c waiting_days=<days>` to `cdk deploy`, **now and every time you deploy**. A deploy without it goes
back to 7. A new value applies to every payment that is flagged from then on, and takes back nothing.

**The schedule** keeps the default retries of EventBridge Scheduler, for up to 24 hours. A day
message that comes late or twice changes nothing, and the next one makes up for a missed day. A
schedule cannot be tagged, so the search by tag of `leftovers` does not list it. It is deleted with
its stack.

### The right to delete

A payment leaves the waiting list by a delete, so `post-parts` may delete items whose keys begin
with `WAITING#`, and no others. This is documented by AWS, and not yet tried there. The
[page about conditions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/specifying-conditions.html)
says under `dynamodb:LeadingKeys`: "For `TransactGetItems` and `TransactWriteItems`, DynamoDB
authorizes each item in the transaction separately. The authorization uses the action for that item
(...) and the partition key value of that item."

If it does not work, the log of `post-parts` shows `AccessDeniedException` for
`dynamodb:DeleteItem`, and no transaction that takes a payment off the list writes anything. The
[check with 1,000 rows](#4-check-it-with-1000-rows) shows it first. Then change the condition in
`infra/cdk/settleguard_infra/post_parts.py`, deploy again and
[send the dead letters back](#dead-letters).

### No day message arrives

This shows the latest day that has arrived. It is `None` if there was none:

```sh
aws dynamodb get-item --table-name settleguard-dev-ledger \
  --key '{"pk": {"S": "CALENDAR"}, "sk": {"S": "CALENDAR"}}' \
  --query Item.latest_day.S --output text
```

If it is more than a day old, look at these:

- The schedule: `aws scheduler get-schedule --name settleguard-dev-daily-message` should show the
  state `ENABLED`.
- The [dead letters](#dead-letters) of the events queue. A message that the schedule could not send
  lands there, with the attributes `ERROR_CODE` and `ERROR_MESSAGE`, as
  [AWS documents](https://docs.aws.amazon.com/scheduler/latest/UserGuide/configuring-schedule-dlq.html).
- The logs of `settleguard-dev-record-events` and `settleguard-dev-post-parts`.

The same role sends the day message and, if that fails, puts it in the dead-letter queue. If the role
is wrong, neither arrives and no alarm fires. The metrics `TargetErrorCount` and
`InvocationsFailedToBeSentToDeadLetterCount` in the namespace `AWS/Scheduler` show it
([AWS](https://docs.aws.amazon.com/scheduler/latest/UserGuide/monitoring-cloudwatch.html)).

### A date far in the future

The stored date never goes back. A day message with a date far in the future, from anyone who can
write to the inbox, flags every waiting payment. Later windows are flagged too, as soon as they are
posted. No money changes, and a row still settles each payment. To correct it, delete the item. The
next day message stores the date again. What was flagged stays flagged until its row comes.

```sh
aws dynamodb delete-item --table-name settleguard-dev-ledger \
  --key '{"pk": {"S": "CALENDAR"}, "sk": {"S": "CALENDAR"}}'
```

## What it costs

Estimates from the [design](design/milestone-2-aws-ingestion.md#cost), before free allowances, at
the prices of `us-east-1` in December 2026.

| One window of | 1,000 rows | 200,000 rows |
|---|---|---|
| Recording facts | $0.005 | $1.00 |
| Posting entries | $0.005 | $0.97 |
| Write conflicts, which are retried | $0.001 | $0.20 |
| Reads, Lambda, SQS and S3 | under $0.01 | about $0.35 |
| **Total** | **about $0.02** | **about $2.50** |

In `eu-north-1`, writes and reads of the table cost about 7% more, and Lambda, SQS and S3 the same.
That makes about $2.70 for 200,000 rows. The run of 2026-12-31 came to
[about $2.57](benchmarks/milestone-2.md#cost-of-the-200000-rows), from its measured use.

Late payments add the following, estimated in the
[design of milestone 3](design/milestone-3-late-payments.md#cost) for `eu-north-1`:

| For 200,000 payments | Extra cost |
|---|---|
| Each paid in its own window | Under $0.01 |
| All paid in a later window | About $0.55 |
| All overdue | About $1.10 |

Opening or closing an exception is now a transaction, which costs twice a plain write. For the
16,026 exceptions of the run above that would be about 1 cent more. The day message and its 16
sections add next to nothing.

Opening an exception also adds an entry to the index of open exceptions, and closing it or putting
it into a case removes the entry. Estimated for `eu-north-1`:

| Extra cost of the index | Added | Added and removed |
|---|---|---|
| The 16,026 exceptions of the run above | About $0.01 | About $0.02 |
| 200,000 overdue payments | About $0.13 | About $0.27 |

This takes one write unit for each entry added or removed, as
[AWS describes it](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.html), at
$0.67 for a million, from the AWS price list of December 2026. AWS does not say on that page whether
a write in a transaction counts twice for an index too, as it does for the table. If so, it is
double. CloudWatch
[counts an index apart from its table](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html),
so the write units that the [AWS check](#4-check-it-with-1000-rows) reports leave these out.

A stack that is deployed but idle costs under $2 a month: checking the queues for messages, three
alarms and storage. It has no servers, and nothing in it has an hourly price.

The budget is a warning, not a limit. AWS updates it a few times a day, so a cost can be there for
hours before an email arrives.

## Before you start

You need:

- an AWS account, of [either type](#which-type-of-account)
- the [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html),
  version 2, recent enough to know `aws login`
- [Node](https://nodejs.org) 22 or later, for the CDK command. CI uses 24.
- [uv](https://docs.astral.sh/uv/)
- an email address for the alerts. In the commands below, replace `<address>` with it. It is given
  with every command and is never stored in the repository.

### Which type of account

AWS has
[two ways to sign up](https://docs.aws.amazon.com/accounts/latest/reference/sign-up-for-aws.html),
and they lead to different accounts:

| | New | Advanced |
|---|---|---|
| You signed up with | Google, Apple, GitHub, Amazon or an AWS Builder ID | An email address and a password for the root user |
| Region | One, [chosen by AWS](https://docs.aws.amazon.com/accounts/latest/reference/project-regions.html) from your country. It is under **Additional Info** of the project in [AWS Settings](https://settings.aws.com) | Any. This page was written with `us-east-1` in mind |
| Root user | None | Yes |
| Administrator rights | You have them | You give them to a user, see below |

In the commands below, replace `<region>` with your Region. In a new account, any other Region is
refused.

**Only in an advanced account**, you also need:

- a user with administrator rights. `PowerUserAccess` is not enough, because the CDK creates roles.
  Use the root user only to set up the account and this user, not for the commands below.
- access to the billing pages for that user. AWS blocks them for everyone but the root user, even
  for administrators, until the root user has once turned on
  [Activate IAM Access](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/control-access-billing.html)
  on the Account page of the console. Without it you cannot see in step 2 whether the budget can
  reach you.

### Sign in

Set up a profile once. A profile is a name under which the AWS CLI keeps a sign-in. In a new
account, use `aws login`. In an advanced one, choose one of the three ways.

**With `aws login`.** You sign in to AWS in the browser, and no lasting key is stored on your
computer. In an advanced account, sign in as the user with administrator rights, not as the root
user.

```sh
aws login --region <region> --profile <profile>
```

[The sign-in lasts](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html) for
up to 12 hours. After that, run the command again.

**With IAM Identity Center**, the AWS service for signing in. No lasting key is stored on your
computer.

> **On the free plan of AWS, this ends the plan.** In an account of its own, Identity Center first
> creates an AWS Organization. AWS then moves the account to the paid plan, and its
> [terms](https://aws.amazon.com/free/terms/) say that Free Tier credits can no longer be used. To
> keep them, use an access key.

[Enable it](https://docs.aws.amazon.com/singlesignon/latest/userguide/getting-started.html) as an
organization instance, because an account instance gives no access to AWS accounts. Give your user
the permission set `AdministratorAccess` for the account. Then:

```sh
aws configure sso
```

It [asks for](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sso.html) a session name
(any), the start URL and the Region of Identity Center, and the scopes (press Enter). After you sign
in in the browser, choose the account and the role `AdministratorAccess` if it asks for them. Press
Enter for the default Region and the output format, and give the profile a name.

**With an access key.**
[Create an IAM user](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_users_create.html) with
console access, which step 2 needs, and the policy `AdministratorAccess`. Then
[create an access key](https://docs.aws.amazon.com/IAM/latest/UserGuide/access-keys-admin-managed.html)
for that user. The key works until you delete it, so keep it secret, and delete it when you no longer
need it. Then:

```sh
aws configure --profile <profile>
```

It asks for the ID of the key and for the secret key. Press Enter for the Region and the output
format.

Then, in every new terminal window. The first line is only for Identity Center:

```sh
aws sso login --profile <profile>
export AWS_PROFILE=<profile>
export AWS_REGION=<region> AWS_DEFAULT_REGION=<region>
aws sts get-caller-identity
```

The last command should show the number of the account you want to use. If it shows another one,
stop and correct the profile. Set both Region variables: the CDK looks at `AWS_REGION` first, while
the AWS check knows only `AWS_DEFAULT_REGION` of the two.

### Check without AWS

These commands create nothing and need no credentials. In the repository root:

```sh
uv sync
```

In `infra/cdk`:

```sh
npm ci
npx cdk synth -q -c alert_email=<address>
```

This should say `Successfully synthesized to` and a folder. A line about feature flags is not an
error. If it says `The address for alerts is missing`, the `-c alert_email=<address>` part was left
out. Every `cdk` command below needs it, also the one that deletes.

## First run

Do the steps in order. **Costs can start with step 1**, and they are small until step 6.

### 1. Prepare the account

Once per account and Region. This creates the stack `CDKToolkit`, with a bucket and roles that the
CDK uses to deploy. In `infra/cdk`:

```sh
npx cdk bootstrap -c alert_email=<address>
```

It should end with `Environment aws://<account>/<region> bootstrapped`. If it reports that access
is denied, the user has no administrator rights.

### 2. Set up the budget

The budget is $10 a month, with an email at 25%, 50% and 100%. It also counts what free credits pay
for, which would otherwise hide the spending. How to make it depends on the Region.

**In most Regions**, `us-east-1` among them, deploy it. In `infra/cdk`:

```sh
npx cdk deploy settleguard-budget -c alert_email=<address>
```

It shows the budget as a new resource and asks whether to deploy. Answer `y`. It should end with
`✅  settleguard-budget`. Every later `cdk deploy` that changes something asks in the same way.

For another amount add `-c monthly_usd=<whole dollars>`, now and whenever you deploy this stack
again.

**In `eu-north-1`**, and a few others such as `ap-northeast-3`, CloudFormation cannot make budgets
(as of December 2026), so the stack does not deploy there. These commands make the same budget
without it. For another amount, change `Amount=10`:

```sh
email_at() {
  echo "Notification={NotificationType=ACTUAL,ComparisonOperator=GREATER_THAN,Threshold=$1,ThresholdType=PERCENTAGE},Subscribers=[{SubscriptionType=EMAIL,Address=<address>}]"
}
aws budgets create-budget --region us-east-1 \
  --account-id "$(aws sts get-caller-identity --query Account --output text)" \
  --budget "BudgetName=settleguard-budget,BudgetType=COST,TimeUnit=MONTHLY,BudgetLimit={Amount=10,Unit=USD},CostTypes={IncludeCredit=false,IncludeRefund=false}" \
  --notifications-with-subscribers "$(email_at 25)" "$(email_at 50)" "$(email_at 100)"
```

It prints nothing if it worked. `us-east-1` is right here, also for a new account, because AWS keeps
all budgets there. To change the budget later, [delete it](#what-stays-after-teardown) and make it
again.

**Confirm the address.** AWS sends budget emails only to
[verified addresses](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-email-recipients.html).
Open the link in the email from AWS within 12 hours, signed in to the same account. Then open the
budget in the AWS console, under Billing and Cost Management, Budgets. If you have no access to that
page, see [Before you start](#before-you-start). The budget should show your address as `Active`. If
it does not:

| Status | Do this |
|---|---|
| `Pending` | Look in the spam folder, or choose **Resend verification** |
| `Inactive` | Choose **Send Notification**, then confirm the email |
| The address is wrong | Deploy the stack again with the right one. If you made the budget with a command, delete it and make it again |

Do not go on until it is `Active`.

### 3. Deploy the system

In `infra/cdk`:

```sh
npx cdk diff "settleguard-dev-*" --security-only --method=template -c alert_email=<address>
```

This changes nothing. It lists the permissions that the next command will create, stack by stack.
The stacks for the alerts and the table are not in the list, because they have none. If you agree
with the list, deploy:

```sh
npx cdk deploy "settleguard-dev-*" -c alert_email=<address>
```

It deploys one stack after the other, and asks before each of the five. It shows the permissions of
the stack, or its new resources if it has none. Answer `y`. Each one should end with `✅` and its
name. If you answer `n`, the stacks before it stay. Run the command again to go on, or do step 5.

If the deployment asks whether the environment has been bootstrapped, do step 1 in this Region. If
the deployment fails for another reason, it names the resource and the cause. Delete what was
created with step 5, and try again once the cause is fixed.

**Check the schedule.** The first day message comes at the first 06:00 UTC after the deployment. Look
at `latest_day` once after that, with the command under
[No day message arrives](#no-day-message-arrives). It should show that day. If you delete the stacks
before, there is nothing to check.

**Confirm the alerts.** AWS sends a second email, to confirm the subscription to the alarms. Without
that, no alarm reaches you. This is needed after every new deploy, and within 48 hours. To check:

```sh
aws sns list-subscriptions --query "Subscriptions[].[Endpoint,SubscriptionArn]" --output text
```

Next to your address there should be a long name that starts with `arn:`. `PendingConfirmation`
means that it is still to be confirmed. If your address is not listed, the 48 hours have passed: do
step 5, then this step again.

### 4. Check it with 1,000 rows

This uploads a generated window, shuffled and with repeats, and waits until it is posted. Then it
uploads a second small window that pays 10 of the payments that wait, and waits up to 10 minutes for
it. Last it compares the ledger with the expected one. In the repository root:

```sh
uv run python -m entrypoints.aws_check run --rows 1000 --json ~/settleguard-1000.json
```

Expect a few minutes, of which 3 are a fixed wait for the metrics. Progress is printed on the way.
After a line that names the window, the report should look like this, with your own values for
`...`. The counts and the estimate are computed from the generator for the default seed, not taken
from a run:

```
parts posted    ok (1 of 1 after ... s)
dead letters    ok (none)
late payouts    ok (10 rows in window check-...-late, posted after ... s)
ledger          ok (1,940 entries of 1,940 expected, 63 exceptions of 63)
digest          ...
expected        ...
trial balance   ok
waiting list    ok (18 payments of 18 expected)

From CloudWatch, for the whole table during the run:
conflicts       ...
throttled       ...
write units     ..., or $... for writes alone at the price of us-east-1

Estimate, not measured: 15,848 write units, or $0.0099 at the price of us-east-1. The figures of the design, without conflicts.

Result: passed
```

In `eu-north-1` the report uses the price of that Region, and the estimate is $0.0106. It knows no
other prices, so elsewhere it uses that of `us-east-1` and says so.

The two digests must be equal. `echo $?` right after the command shows its exit status:

| Status | Meaning | Do this |
|---|---|---|
| 0 | Passed | Go on |
| 1 | Failed: a wrong ledger or waiting list, a dead letter, or a window not posted in time | Read the line that says `FAILED`. For a dead letter, see [Dead letters](#dead-letters) |
| 2 | Could not run, or lost AWS on the way | Read the last line. After an upload, the window may still be posted: see [Watch a window](#watch-a-window) |

Run one check at a time on a stack, because the write units are counted for the whole table. The
check refuses to start while a dead-letter queue is not empty.

**If the late payouts are not posted**, the line says why if it can, and the log of `post-parts` tells
more. A refused [right to delete](#the-right-to-delete) looks like this. The report may still say
`dead letters    ok (none)`, which is true at that moment: the message is hidden in the parts queue,
and reaches the dead letters, with the alarm, after 5 attempts, about 2.5 hours later.

If there are dead letters, the report shows the `reason` of up to 10 messages per queue. Reading them
needs `sqs:ReceiveMessage` for you, which the administrator rights include.

With `-c waiting_days=1`, a run that goes on past 06:00 UTC of the next day can see its waiting
payments flagged, and fail.

**If you stop here, also after a failed check, do step 5.** Otherwise the stack stays and keeps
costing a little.

### 5. Delete the system and look for leftovers

**This deletes the bucket with its files, the table, the queues and the logs.** In `infra/cdk`:

```sh
npx cdk destroy "settleguard-dev-*" -c alert_email=<address>
```

It names the five stacks and asks once. Answer `y`. It deletes one after the other, from
`settleguard-dev-split-files` to `settleguard-dev-alerts`, and each should end with `destroyed`. If
one fails, it names the resource that could not be deleted, and the stacks after it are still there.
Run it again.

If it says `not deployed, nothing to destroy`, the stacks are already deleted, or you are in another
account or Region than the one you deployed to. Compare them with step 1 before you go on:

```sh
aws sts get-caller-identity
echo $AWS_REGION $AWS_DEFAULT_REGION
```

Then, in the repository root:

```sh
uv run python -m entrypoints.aws_check leftovers
```

It should say `Nothing is left of the environment dev in` and your Region. Otherwise it lists what
it found:

| Line | Do this |
|---|---|
| `stack` | This stack is still there. Run `cdk destroy` again. |
| `tagged` | AWS can list a deleted resource for a while. Look again later. If it stays and there is no line `stack`, delete it in the console. |
| `log group` | `aws logs delete-log-group --log-group-name <name>` |

### 6. Repeat with 200,000 rows

**This is the step that costs money, about $2.50, or $2.70 in `eu-north-1`.** Do it only if step 4
passed and its write units are close to the estimate. The design expects conflicts to add up to about
a tenth.

Do step 3 again, including the confirmation of the alerts. Then, in the repository root:

```sh
uv run python -m entrypoints.aws_check run --rows 200000 --json ~/settleguard-200000.json
```

On 2026-12-31, before late payments, the window was posted after 36 minutes, and the whole check
took 43. It can take longer even if all is well, so the check waits up to 180 minutes. Change that
with `--timeout-minutes <minutes>`. Keep the computer awake. If the check stops, the stack still finishes
the window.

Then do step 5 again. The results of both runs belong in
[docs/benchmarks/milestone-2.md](benchmarks/milestone-2.md#results-on-aws), next to those of
2026-12-31. CloudWatch keeps the logs for a week, and step 5 deletes them.

## Upload your own file

The commands from here on use two helpers. Paste them into the terminal first:

```sh
stack_output() {
  aws cloudformation describe-stacks --output text \
    --query "Stacks[?starts_with(StackName, 'settleguard-dev-')].Outputs[] | [?OutputKey=='$1'].OutputValue"
}
queue_arn() {
  aws sqs get-queue-attributes --queue-url "$(stack_output "$1")" \
    --attribute-names QueueArn --query Attributes.QueueArn --output text
}
```

A file holds one event per line. This one is a complete window with one payment. Save it as
`demo-1.jsonl`:

```json
{"type": "payment_captured", "event_id": "demo-1-capture", "window_id": "demo-1", "payment_ref": "PAY-0000000001-95", "amount_minor": 1250, "currency": "EUR", "expected_fee_minor": 66}
{"type": "settlement_row", "event_id": "demo-1-row", "window_id": "demo-1", "payment_ref": "PAY-0000000001-95", "gross_minor": 1250, "fee_minor": 66, "net_minor": 1184, "currency": "EUR"}
{"type": "window_closed", "event_id": "demo-1-close", "window_id": "demo-1", "expected_captures": 1, "expected_rows": 1, "window_date": "2027-01-01"}
```

In the folder of the file:

```sh
aws s3 cp demo-1.jsonl "s3://$(stack_output InboxName)/inbox/demo-1.jsonl"
```

It should say `upload:` and the two names. Rules for files:

- The name starts with `inbox/` and ends with `.jsonl`, in lower case. **Any other file is ignored
  without a message.**
- The close event gives the date of the window, as `YYYY-MM-DD`. Without it, it goes to the
  dead letters.
- **Every file needs a new name.** If a file is replaced before it was read, its old events are
  lost.
- A window can be split over any number of files, in any order. Repeated events do no harm.
- A file has to be read within 5 minutes, estimated at about a million lines. Use several files for
  more.
- A line over 1,000,000 bytes goes to a dead-letter queue. This is a little stricter than SQS
  itself.

### Watch a window

```sh
aws dynamodb query --table-name settleguard-dev-ledger \
  --key-condition-expression "pk = :pk" \
  --expression-attribute-values '{":pk": {"S": "WINDOW#demo-1"}}' \
  --query "Items[].sk.S" --output text
```

| Output | Meaning |
|---|---|
| Nothing | The window still waits for events |
| `WINDOW` | All events have arrived, and the window is closed |
| `PART#00001#00000` | A part is posted. The first number is how many parts there are, and the second one counts from 0. The window is done when all of them are listed. |

The status of one payment should be `SETTLED` in the end:

```sh
aws dynamodb get-item --table-name settleguard-dev-ledger \
  --key '{"pk": {"S": "PAYMENT#PAY-0000000001-95"}, "sk": {"S": "PAYMENT"}}' \
  --query Item.status.S --output text
```

Each function writes one line per call to its log. It counts what became of the messages, and how
many `failed`. For the other functions, put `settleguard-dev-split-files` or
`settleguard-dev-post-parts` at the end:

```sh
aws logs tail /aws/lambda/settleguard-dev-record-events --since 1h
```

## Dead letters

An alarm email means that a dead-letter queue is no longer empty. No further email comes until the
queue has been emptied. Messages are kept for up to 14 days.

**1. Read them.** Use `FilesDeadLettersUrl`, `EventsDeadLettersUrl` or `PartsDeadLettersUrl`:

```sh
aws sqs receive-message --queue-url "$(stack_output EventsDeadLettersUrl)" \
  --max-number-of-messages 10 --message-attribute-names All
```

This shows up to 10 messages and hides them for 30 seconds. There are two kinds:

- With an attribute `reason`: our code set the message aside, and the reason says why. If it starts
  with `still waiting for facts`, the window misses events. For any other reason, trying again does
  not help. A line that could not be sent also has the `file` and the `line`.
- Without `reason`: either the function failed 5 times and SQS moved the message, and the cause is
  in the log of the function. Or the [schedule could not send](#no-day-message-arrives) it, and then
  it has the attribute `ERROR_CODE`.

**2. Remove the cause.** For a window that misses events, upload them in a new file. For a bad line,
upload the corrected line in a new file.

**3. Send them back.** A message with `ERROR_CODE` comes from the schedule and need not be sent back,
because the next day message makes up for it. If the command moves it anyway, it ends up here again:
in the [example of AWS](https://docs.aws.amazon.com/scheduler/latest/UserGuide/configuring-schedule-dlq.html)
its body is a wrapper with `MessageBody` and `QueueUrl`, and not the day message, and our handler
sets such a body aside. It may stay until it expires after the 14 days that the queue keeps messages,
but until the queue is empty the alarm sends no further email.

The command below moves every message of the queue. Those that can never succeed, such as one from
the schedule, end up in the dead-letter queue again. SQS does not know where a message came from if
our code put it there, so name the destination:

```sh
aws sqs start-message-move-task \
  --source-arn "$(queue_arn EventsDeadLettersUrl)" \
  --destination-arn "$(queue_arn EventsQueueUrl)"
```

For parts and for sections of the waiting list, use `PartsDeadLettersUrl` and `PartsQueueUrl`. Only
SQS puts messages in the queue for files, so there the destination can be left out:

```sh
aws sqs start-message-move-task --source-arn "$(queue_arn FilesDeadLettersUrl)"
```

Each command should show a `TaskHandle`. To see whether the move is `COMPLETED`:

```sh
aws sqs list-message-move-tasks --source-arn "$(queue_arn EventsDeadLettersUrl)"
```

Sending a message twice does no harm. **To delete all messages of a queue instead**, for example so
that the AWS check can run again:

```sh
aws sqs purge-queue --queue-url "$(stack_output EventsDeadLettersUrl)"
```

## How long things take

These times follow from the settings of the stack. A window can be healthy and still look stuck.

| What | Time |
|---|---|
| A close event that finds events missing looks again | After 30 seconds, then twice as long each time, up to 15 minutes |
| So a window closes after its last event | Within about 15 minutes |
| A window that stays incomplete goes to the dead-letter queue | After about 24 hours |
| A failed event is tried again | After 6 minutes |
| A failed file, part or section is tried again | After 30 minutes |
| A message that keeps failing goes to the dead-letter queue | After 5 attempts: about 30 minutes for events, 2.5 hours for files, parts and sections |
| A payment without a row is flagged | With the first day message dated at least 7 days (the waiting days) after its window. If the window is posted later than that message, as soon as it is posted |

## What stays after teardown

Two stacks stay on purpose. Neither is listed by `leftovers`.

**`settleguard-budget`** keeps watching the account. To delete it, in `infra/cdk`:

```sh
npx cdk destroy settleguard-budget -c alert_email=<address>
```

If you made the budget with a command, delete it with one:

```sh
aws budgets delete-budget --region us-east-1 --budget-name settleguard-budget \
  --account-id "$(aws sts get-caller-identity --query Account --output text)"
```

**`CDKToolkit`** holds the uploaded code and templates, which cost next to nothing, and the roles
that `cdk destroy` needs. **Delete it only after the stacks of the system and `settleguard-budget`
are all gone**, and only if nothing else in the account uses the CDK:

```sh
aws cloudformation delete-stack --stack-name CDKToolkit
```

This leaves its bucket behind. Empty and delete it in the S3 console. Its name starts with `cdk-`
and ends with the account number and the Region.

## If something goes wrong

| What you see | Cause | Do this |
|---|---|---|
| `You must specify a region.` | `AWS_DEFAULT_REGION` is not set | [Sign in](#sign-in) again in this terminal |
| `Unable to locate credentials` | `AWS_PROFILE` is not set | The same |
| A message that ends with `Please reauthenticate using 'aws login'`, or `Error loading login session token` | The sign-in is over | Run `aws login --profile <profile>` |
| `explicit deny in a service control policy` | In a new account: this is not its Region | Compare `echo $AWS_REGION $AWS_DEFAULT_REGION` with the Region in AWS Settings |
| `Unrecognized resource types` for `settleguard-budget` | CloudFormation cannot make budgets in this Region | Make it with the command in [step 2](#2-set-up-the-budget) |
| `there is no stack settleguard-... in ...` | It is not deployed, or in another Region | Compare the Region with the one of step 1 |
| A file was uploaded and nothing happens | Its name breaks a rule | See the rules for [files](#upload-your-own-file) |
| `You must wait 60 seconds after deleting a queue` | The stacks were deleted just before, and the new queues have the same names | Wait a minute, and deploy again |
| `AccessDenied` for a file in the log of `settleguard-dev-split-files` | The file no longer exists. The function may not list the bucket, so S3 does not say that it is missing. | Upload it under a new name |
| No alarm email, although a dead-letter queue is not empty | The subscription was not confirmed, or an email was already sent for this queue | See step 3 of the [first run](#3-deploy-the-system) |
| Payments stay waiting for more than 7 days | No day message arrives, `waiting_days` is larger than 7, a contradiction in the ledger stops their section of the waiting list, or their window was closed with a date in the future | See [No day message arrives](#no-day-message-arrives). Check the `-c waiting_days` of the last deploy, and look for `PostingConflictError` in the [dead letters](#dead-letters) of the parts queue. Check `window_date` in the close event: once the window is closed, a corrected close event is refused, and only a row settles such a payment |
| New windows are flagged as soon as they are posted | The stored date is far in the future. Or the window is dated the waiting days back or more, and then this is as intended | See [A date far in the future](#a-date-far-in-the-future) |
| `waiting_days must be ...` from a `cdk` command | The number is not from 1 to 365, or not written in digits | Correct `-c waiting_days=` |
| The check says that a dead-letter queue was not empty | Messages of an earlier run | See [Dead letters](#dead-letters) |
