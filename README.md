# SettleGuard

[![CI](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/ci.yml/badge.svg)](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/ci.yml)
[![Security](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/security.yml/badge.svg)](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/security.yml)

SettleGuard reconciles a payment provider's settlement rows against a double-entry ledger. It is
built so that redelivered, reordered and interrupted processing does not post a payment twice. A
payment can be paid out days after the sale, and is then settled when its row arrives.

The same core runs in two ways: as a worker on one machine, and as a stack on AWS that takes files
from S3 and posts them with Lambda. On AWS it posted 200,000 rows without a double or missing entry,
see the [results](#on-aws). The tests and the benchmark need no AWS account, because they use
DynamoDB Local. The data is synthetic, and there is no LLM yet.

## What it does

A reconciliation window is one batch of sales and payouts, for example those of one day. It holds
two kinds of fact: payments captured in our own books, and settlement rows claimed by the provider.
A close event gives the date of the window and says how many of each to expect.

1. Every capture and row is stored once, as it arrives, in any order.
2. When the close event finds all of them, the window is frozen.
3. A pure function compares the rows with the captures.
4. Each captured payment with a unique reference gets a journal entry. A row that fits its payment
   gets a settlement entry, whether the sale is in this window or in another one.
5. A row or capture that does not fit becomes an exception with a reason code and the IDs of the
   events behind it, such as `amount_mismatch`, `duplicate_row` or `garbled_reference`.

A provider often pays days after the sale. A payment without a row is not an exception: it waits.
Take a sale of €100 in the window of 1 January. A row in the window of 3 January settles it. If no
row has come when the system learns that it is 8 January, the sale becomes a
`missing_in_settlement` exception. A row after that still settles it and closes the exception. The
7 days are a setting. The date comes from a daily message, which a schedule sends on AWS.

A row can also come before its sale. It is a `missing_in_ledger` exception until the sale arrives.
Then the exception is closed and the row is compared with the sale.

Money is integer minor units. A journal entry whose debits and credits differ cannot be
constructed.

## Quick start

Needs [uv](https://docs.astral.sh/uv/), Docker, and [Node](https://nodejs.org) 22 or later. The
tests of the AWS stack use the CDK, which runs on Node. Run from the repository root.

```sh
uv sync
docker compose -f infra/local/compose.yaml up -d   # DynamoDB Local on 127.0.0.1:18000
uv run pytest -n 4
uv run python -m entrypoints.bench                 # about 80 seconds on an M3 Max
```

The credentials in these commands are dummies and the endpoint is local. Without Docker,
`uv run pytest -m "not db"` runs the tests that need no database. Without Node, add
`--ignore tests/infra`.

To deploy the stack on AWS, follow [docs/aws.md](docs/aws.md). It costs money.

## Proofs

| Claim | Rerun it |
|---|---|
| The same events, reordered and redelivered, give the same ledger | `uv run pytest tests/proofs/test_replay.py` |
| Files that go through the Lambda handlers give that ledger too | `uv run pytest tests/proofs/test_pipeline.py` |
| A worker killed with SIGKILL and restarted gives the same ledger | `uv run pytest tests/proofs/test_crash.py` |
| So does a Lambda handler that is killed and gets its message again | `uv run pytest tests/proofs/test_crash_in_parts.py` |
| Many writers that get in each other's way give the same ledger | `uv run pytest tests/proofs/test_contention.py` |
| The templates of the AWS stacks keep the rules on cost, safety and teardown | `uv run pytest tests/infra` |
| 200,000 rows are matched, recorded and posted in parts, and agree with an answer key | `uv run python -m entrypoints.bench --post-rows 200000 --facts-per-part 10000` |
| 200,000 rows go through the stacks on AWS, reordered and with repeats, and give the expected ledger | `uv run python -m entrypoints.aws_check run --rows 200000`, after [deploying](docs/aws.md). It costs about $2.60 |
| Windows and days in any order, repeated, give one result, also for late payments | `uv run pytest tests/proofs/test_replay_history.py` |
| A Lambda handler killed in the middle of a late payment leaves nothing undone | `uv run pytest tests/proofs/test_crash_late_payments.py` |
| 200,000 late payments are settled, and 200,000 overdue ones are flagged | `uv run python -m entrypoints.bench --post-rows 20 --facts-per-part 10000 --late-payments 200000` |

"Same ledger" means an equal hash over every journal entry, payment status and open exception. The
tests of late payments also compare which payments wait. They name [two
cases](docs/design/milestone-3-late-payments.md#the-same-result) in which the order can be seen.

**Replay.** Ten shuffles of a 60-row window, each with 30 extra deliveries, go into ten empty
ledgers and give one hash. Once each window has closed, 30 repeated facts and the close event are
delivered again, and the hash stays the same. Ten shuffles of two interleaved windows also give one
hash, and ten replays into a single ledger leave its hash unchanged. Hypothesis also searches
for two orderings of small, awkward windows that disagree: 300 examples in memory and 25 on DynamoDB
Local. For late payments, ten shuffles of 5 windows and their day messages give one result, which
equals an answer key, and ten replays into one ledger change nothing. Hypothesis compares small
histories with a simple model of the rules that shares no code with the matching or with the
payment cards.

**Pipeline.** A 60-row window, with a quarter of its events repeated, goes through the three real
Lambda handlers as three files. A simulated queue between them reorders, repeats and redelivers
messages. Ten random runs in memory and three on DynamoDB Local give the hash of a window closed in
one go. The hash also stays the same if writes to the ledger or messages to a queue fail now and
then. Five windows and their day messages go through the handlers too, and give their answer key.

**Crash.** A real worker process is killed with SIGKILL before a ledger write, after a ledger write,
and before acknowledging a message, at the first, seventh and last occurrence of each, and also
three times in a row. No exception handler or cleanup runs. After a restart the hash equals that of
a run that was never killed. The Lambda handlers are killed in the same way: around ledger writes,
before a part is recorded as posted, and while a close event is sending its parts. These runs use a
30-row window and one posting thread, so that the kill lands at the same place every time. The
database and the queue files stay up: this is a crash of the worker, not of the storage. For late
payments, a handler is killed between two writes that belong together, and at points all over a
history of windows and days.

**Contention.** On AWS, two transactions that touch the same item at the same time conflict, and one
is cancelled. DynamoDB Local never does that, so the tests put a client in front of it that imitates
the rule. Twenty threads then record one window, a window closes while its facts are redelivered
without a pause, and two workers post the same part at once. Two workers also meet at the same
payments: a sale and its payout at the same moment, two payouts for one sale, and a day message
while its payments are being settled.

**Benchmark.** See [Measured results](#measured-results).

## Design

```mermaid
flowchart TD
    G["Generator"] -->|"events"| Q["Queue (SQLite file)"]
    Q --> W["Worker"]
    W -->|"capture or row"| F[("Facts")]
    W -->|"close event"| C{"All expected facts stored?"}
    C -->|"not yet: requeue"| Q
    C -->|"yes: freeze the window"| M["Matcher (pure function)"]
    F --> M
    M -->|"captures and clean matches"| T["Conditional transaction"]
    T --> L[("Ledger")]
    M -->|"exceptions"| E[("Exceptions")]
    W -->|"day message: flag what is overdue"| T
    W -->|"message that can never succeed"| D["Dead-letter list"]
```

This is the local worker. [On AWS](#on-aws) the same steps are spread over three functions. Facts,
ledger, exceptions and what late payments need share one DynamoDB table. The tests feed the worker
through the queue. The benchmark calls the same use cases directly, without the queue.

**Record first, match at close.** Matching as events arrive would make the journal depend on their
order. Here nothing posts until the set of facts of a window is complete and frozen, and the
matcher's result for a window depends only on that set. Freezing is atomic: storing a fact and
closing the window are conditional transactions on the same items, so a fact is either in before the
close or rejected.

**One card for each payment.** It holds the sale, once that has arrived, and how far the payment is:
`CAPTURED` or `SETTLED`, waiting or overdue. Windows that bring the sale and the row of a payment
meet at this card, in any order and also at the same moment.

**Posting.** One transaction writes the card, only if it is still as it was read, and the journal
entry, only if its ID is absent. Entry IDs are `capture:<payment_ref>` and `settle:<payment_ref>`,
so a payment can be settled only once. A retry finds on the card what was done and does not do it
again. An entry that the card does not know of stops with an error. So a close that was interrupted
can simply run again.

**Why DynamoDB's request token is not enough.** `TransactWriteItems` accepts a
`ClientRequestToken`, but it only makes a repeat harmless for 10 minutes. A message redelivered
after a longer outage would count as a new request. SettleGuard does not rely on the token: the
conditions above check stored data, which does not expire.

### On AWS

```mermaid
flowchart TD
    I["S3 inbox: files with one event per line"] --> FQ["Files queue"]
    FQ --> S["SplitFiles"]
    S -->|"one message per line"| EQ["Events queue"]
    EQ --> R["RecordEvents"]
    R -->|"capture or row"| F[("Facts")]
    R -->|"close event, facts missing: wait"| EQ
    R -->|"close event, all facts stored: freeze the window, one message per part"| PQ["Parts queue"]
    D["Daily schedule"] -->|"day message"| EQ
    R -->|"day message: one message per section of the waiting list"| PQ
    PQ --> P["PostParts"]
    F --> P
    P -->|"captures and clean matches"| L[("Ledger")]
    P -->|"what does not fit, and what is overdue"| E[("Exceptions")]
```

`SplitFiles`, `RecordEvents` and `PostParts` are Lambda functions: code that AWS runs when a message
arrives. S3 stores the files, and SQS queues carry the messages. No function runs while there is no
work. Once a day a schedule sends the date, so that payments which have waited too long are flagged.
The waiting payments are on a list in the table, in 16 sections. Each function has a stack of its
own, with its queue. The table has another, and so do the alerts. All names start with the
environment, such as `settleguard-dev-ledger` for the table.

**Posting in parts.** One call of `PostParts` may take 5 minutes, so a window is posted in parts of
about 10,000 facts. A payment belongs to a part by a hash of its reference. Each payment is decided
from the window's events with its reference and from its own card, so posting the parts gives the
same result as posting the window. A part that is interrupted or delivered twice finds what is done
and continues.

**Many writers.** Every new fact checks one of 99 gate items of its window, and closing the window
writes all of them. More gates mean fewer conflicts between facts that arrive together. Conflicts
and throttling are retried with growing, random delays. At most 10 functions run at once.

**Messages that fail.** Every queue has a dead-letter queue, where a message goes that can never
succeed or has failed 5 times, and an alarm that sends an email. One bad message does not hold up
the others, except that its window waits if a fact is missing.

The reasons behind these choices are in the
[design of milestone 2](docs/design/milestone-2-aws-ingestion.md) and, for late payments, in the
[design of milestone 3](docs/design/milestone-3-late-payments.md). Those for the stacks are in
[docs/architecture.md](docs/architecture.md#stacks-on-aws). For deployment, cost and operation see
[docs/aws.md](docs/aws.md).

## Layers

| Path | Holds | May depend on |
|---|---|---|
| `src/domain/models` | Events, matcher, payment cards, journal rules, errors, event encoding | Standard library |
| `src/domain/ports` | The interfaces that the services need | `domain/models` |
| `src/domain/services` | One class for each use case, and the steps they share | `domain/ports`, `domain/models` |
| `src/adapters` | The ports, implemented on DynamoDB, SQS, S3 and SQLite, a package for each | `domain/ports`, `domain/models` |
| `src/config` | The settings, read from environment variables | `domain/models` |
| `src/synthetic` | Seeded data generator with an answer key | `domain/models` |
| `src/entrypoints` | The Lambda handlers, the benchmark, the check of a deployed stack, and the wiring that connects them to the adapters | All of the above |
| `infra/cdk` | The AWS stacks, written in Python with the CDK | `entrypoints/lambdas`, for the handlers and types, and `config`, for the names of their environment variables |
| `infra/local` | Docker Compose file for DynamoDB Local | |

`uv run lint-imports` fails if an import in `src` points outwards, if a model imports a port or a
service, if an adapter imports a service, if `domain` imports `boto3`, `botocore` or `sqlite3`, if a
module of `entrypoints` imports an adapter without being listed for it in `pyproject.toml`, or if
one Lambda function imports the code of another. A test lists the standard modules that `domain` may
import, and none of them does I/O.

Each service is a class that is given the interfaces it needs and no others. They are defined in
`domain/ports`, one for each role, such as `PaymentCardPort` or `FactReaderPort`. Rules such as "a
late fact is rejected" live in the services, not in the database code. The tests in `tests/contract`
run against each implementation of the fact store, the ledger with its cards, the exceptions, the
calendar, the notices and the queue, including the in-memory ones used by fast tests. A replacement
adapter has to pass the same tests. The SQS and S3 adapters are tested against `moto`, which
imitates both inside the test process.

The local worker and `RecordEvents` share the rules for a single event, in `EventHandlingService`.
The loops around them differ, because the local queue is first in, first out, and SQS is not.

[docs/architecture.md](docs/architecture.md) lists the ports, the services and the stacks on
AWS, and gives the reasons for this structure.

## Automated checks

GitHub Actions runs these on every pull request and on `main`:

| Check | What it covers |
|---|---|
| Lint, types and layers | Ruff with its security rules, formatting, strict mypy, import rules |
| Tests and proofs | Every test and every proof except the benchmark, against DynamoDB Local. Fails below 95% coverage, branches included |
| Infrastructure synthesizes | The CDK turns the stacks into templates, without AWS credentials |
| Package installs without dev tools | The built wheel imports in a clean environment |
| Dependencies and workflows | Known vulnerabilities in locked packages, and unsafe workflow settings |
| CodeQL | Static security analysis of the Python code and the workflows |

CI has no AWS credentials and deploys nothing. The security checks also run weekly. The benchmark is
not run there, because shared machines give unreliable timings.

## Measured results

### On AWS

One run with 200,000 rows on 2026-12-31, in `eu-north-1`. The events were uploaded in random order,
and 5% of them twice. It was made before late payments were built, which have not run on AWS.

| | Result |
|---|---|
| Journal entries | 385,944 of 385,944 expected |
| Exceptions | 16,026 of 16,026 expected |
| Ledger | Hash equal to the expected one, trial balance zero in every currency |
| Dead letters | 0 |
| Write conflicts and throttled writes | 9,594 and 123, all retried |
| Time until everything was posted | 36 minutes |
| Cost | About $2.57, from the measured use |

The timeline, the limits and the cost in detail are in
[docs/benchmarks/milestone-2.md](docs/benchmarks/milestone-2.md#results-on-aws).

### On one machine

Not a measure of AWS throughput. One run with 200,000 rows, posted in parts, before late payments
were built, on an Apple M3 Max (14 CPUs), Python 3.13.18, DynamoDB Local 3.3.2:

| Stage | Rows | Handled | Seconds | Rate |
|---|---|---|---|---|
| Generate | 200,000 | 200,000 rows | 1.15 | 174,614 rows/s |
| Match, median of 3 | 200,000 | 200,000 rows | 1.10 | 181,885 rows/s |
| Record facts | 200,000 | 397,966 facts | 375.87 | 1,059 facts/s |
| Close and post | 200,000 | 385,944 entries | 310.19 | 1,244 entries/s |

| Step that one function does on AWS | Took here | Time limit on AWS |
|---|---|---|
| Close the window | 5.4 s | 60 s |
| Post the slowest of 40 parts | 8.0 s | 300 s |

Matching agreed with the answer key, the trial balance was zero in every currency, the ledger held
385,944 of the 385,944 entries the matcher's result calls for, and closing a 1,000-row window again
posted 0 entries twice.

Details and method: [docs/benchmarks/milestone-2.md](docs/benchmarks/milestone-2.md). The results of
the first version, which posted a window in one go, are in
[docs/benchmarks/milestone-1.md](docs/benchmarks/milestone-1.md).
Late payments are measured in [their own benchmark](docs/benchmarks/milestone-3-late-payments.md).

### What the local tests cannot show

- **Speed, throttling and cost on AWS.** The speed of DynamoDB Local says nothing about them.
- **Real conflicts.** DynamoDB Local never raises them. The imitation follows the AWS documentation
  and was not compared with AWS.
- **Time limits, memory and permissions.** No test runs a handler inside Lambda. The tests check
  what the role of each function allows, but nothing enforces it. Among these is the limited right to
  delete, which takes a payment off the waiting list.
- **The daily schedule.** No test runs it.

`python -m entrypoints.aws_check run` sends a window through a deployed stack, then a second small
one with late payouts. It compares the ledger with the expected one, and reports the time,
conflicts, throttling and write units. The results [above](#on-aws) are from its first version,
without late payouts. It is run by hand, because it needs deployed stacks and costs money.

## Known limits

- **Refunds and chargebacks** are not handled. A negative row is reported as an exception. A refund
  line that shares the original row's reference in the same window makes the two rows differ, so the
  group becomes one `duplicate_row` and the original payment is not settled. In a later window it is
  an `amount_mismatch`.
- **Partial payouts** are not added up. Two rows of €50 for a sale of €100 are exceptions, and the
  payment is not settled.
- **Late payments have not run on AWS.**
- **Completion relies on declared counts.** If a close event declares too few facts, whichever
  arrives after the window closes is dead-lettered, so which one is left out depends on arrival
  order. If it declares too many, the window never closes. On AWS its close event is dead-lettered
  after about 24 hours. More stored facts than declared stops the window with nothing posted.
- **A payment reference reused across windows** for a second sale is a `duplicate_capture`, and the
  rest of that window is posted. The first sale processed is the one in the ledger, so if the two
  amounts differ, the ledger depends on the order. Correcting it would need reversing entries, which
  are not built. Likewise, of two correct rows in different windows, the first processed settles the
  payment.
- **Reused event IDs.** The order guarantee covers identical redeliveries. If two different facts
  in one window share an event ID, the first to arrive is kept and the second is dead-lettered.
  Event IDs are not checked across windows.
- **Size limits.** An amount beyond 10^15 minor units, an event or window ID over 128 bytes, a row
  reference over 256 bytes, text that is not valid UTF-8, or on AWS a line over 1,000,000 bytes
  sends the message to the dead letters. Its window then waits for a fact that is not coming.
- **Unknown errors stop the local worker.** Conflicts, throttling and the AWS client's own temporary
  errors are retried, and listed permanent errors are dead-lettered. Anything else stops the worker
  until someone acts, because the local queue has no receive limit. On AWS, SQS dead-letters a
  message after 5 attempts.
- **The local queue** supports one consumer process at a time.
- **Files on AWS.** Only names under `inbox/` that end in `.jsonl`, in lower case, are processed,
  and any other file is ignored silently. Every file needs a new name. It has to be split within 5
  minutes, estimated at about a million lines.
- **Window size.** Designed for 200,000 rows, and tested at that size but not beyond. Every
  part reads through the whole window, so reads grow with the square of its size. All events that
  share a reference are in one part, which must be posted within 5 minutes. The rows of one
  reference are posted one after the other. So thousands of rows for one unknown payment, or
  thousands of identical rows for a captured one, can exceed that time. Such a payment is posted
  last in its part, so all others of the part are posted. Those of them that are overdue already are
  flagged by the next daily message. The part is then dead-lettered, with some exceptions of the
  large payment missing, and with identical rows that payment stays unsettled. Sending the part again
  starts from the first row, so it does not help. Nothing is posted wrongly or twice.
- **A window dated far in the future**, such as 2072-01-01 in place of 2027-01-01, is accepted. Its
  payments without a row are not flagged until 7 days, the waiting days, after that date. Once the
  window is closed, a corrected close event is refused, because the first date is stored. No money is
  wrong, and a row still settles each payment.
- **Trust.** Anyone who can write to the inbox can add captures as well as rows, and day messages. A
  date far in the future flags the waiting payments, and later windows too, until the stored date is
  [corrected by hand](docs/aws.md#a-date-far-in-the-future).
- **Exceptions are stored, not resolved.** The system closes `missing_in_settlement` and
  `missing_in_ledger` itself when what was missing arrives. Nothing acts on the others yet.
- **Ledger reads scan the whole table.** They serve tests and checks, not production queries.

## Milestones

| | Scope | Status |
|---|---|---|
| 1 | Local core: matching, ledger, replay and crash proofs, benchmark | Built |
| 2 | AWS ingestion and posting with CDK | Built, and run on AWS |
| 3 | Payments that settle in a later window. Exception handling with Amazon Bedrock, a policy check and human approval | Late payments: built, not yet run on AWS. Exception handling: not built |
| 4 | Settlement reports of Stripe and PayPal, with refunds, tested on sample files in their published formats | Not built |
| 5 | LLM evaluation, failure drills, dashboards | Not built |

The designs are in [docs/design/milestone-1-local-core.md](docs/design/milestone-1-local-core.md),
[docs/design/milestone-2-aws-ingestion.md](docs/design/milestone-2-aws-ingestion.md) and
[docs/design/milestone-3-late-payments.md](docs/design/milestone-3-late-payments.md).

## License

[MIT](LICENSE)
