# SettleGuard

[![CI](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/ci.yml/badge.svg)](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/ci.yml)
[![Security](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/security.yml/badge.svg)](https://github.com/KaramHassoun1/settleguard-payment-reconciliation/actions/workflows/security.yml)

SettleGuard reconciles a payment provider's settlement rows against a double-entry ledger. It is
built so that redelivered, reordered and interrupted processing does not post a payment twice.

It is a portfolio project. Milestone 1 runs on one machine, against DynamoDB Local, with no AWS
account and no LLM. The data is synthetic.

## What it does

A reconciliation window holds two kinds of fact: payments captured in our own books, and settlement
rows claimed by the provider. A close event says how many of each to expect.

1. Every capture and row is stored once, as it arrives, in any order.
2. When the close event finds all of them, the window is frozen.
3. A pure function matches rows to captures.
4. Each captured payment with a unique reference gets a journal entry, and each clean match gets a
   settlement entry.
5. Everything else becomes an exception with a reason code and the IDs of the events behind it,
   such as `amount_mismatch`, `duplicate_row` or `garbled_reference`.

Money is integer minor units. A journal entry whose debits and credits differ cannot be
constructed.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and Docker. Run from the repository root.

```sh
uv sync
docker compose -f infra/local/compose.yaml up -d   # DynamoDB Local on 127.0.0.1:18000
uv run pytest -n 4
uv run python -m settleguard.entrypoints.bench     # about 70 seconds on an M3 Max
```

The credentials in the code are dummies and the endpoint is local. Without Docker,
`uv run pytest -m "not db"` runs the tests that need no database.

## Three proofs

| Claim | Rerun it |
|---|---|
| The same events, reordered and redelivered, give the same ledger | `uv run pytest tests/proofs/test_replay.py` |
| A worker killed with SIGKILL and restarted gives the same ledger | `uv run pytest tests/proofs/test_crash.py` |
| Matching handles 200,000 rows and agrees with an answer key | `uv run python -m settleguard.entrypoints.bench` |

"Same ledger" means an equal hash over every journal entry, payment status and exception.

**Replay.** Ten shuffles of a 60-row window, each with 30 extra deliveries, go into ten empty
ledgers and give one hash. Once each window has closed, 30 repeated facts and the close event are
delivered again, and the hash stays the same. Ten shuffles of two interleaved windows also give one
hash, and ten replays into a single ledger leave its hash unchanged. Hypothesis also searches
for two orderings of small, awkward windows that disagree: 300 examples in memory and 25 on DynamoDB
Local.

**Crash.** A real worker process is killed with SIGKILL before a ledger write, after a ledger write,
and before acknowledging a message, at the first, seventh and last occurrence of each, and also
three times in a row. No exception handler or cleanup runs. After a restart the hash equals that of
a run that was never killed. These runs use a 30-row window and one posting thread, so that the
kill lands at the same place every time. The database and the queue file stay up: this is a crash
of the worker, not of the storage.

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
    W -->|"message that can never succeed"| D["Dead-letter list"]
```

Facts, ledger and exceptions share one DynamoDB table. The tests feed the worker through the queue.
The benchmark calls the same use cases directly, without the queue.

**Record first, match at close.** Matching as events arrive would make the journal depend on their
order. Here nothing posts until the set of facts is complete and frozen, and the matcher's result
depends only on that set. Freezing is atomic: storing a fact and closing the window are conditional
transactions on the same items, so a fact is either in before the close or rejected.

**Posting.** One transaction writes the journal entry, only if its ID is absent, and moves the
payment from absent to `CAPTURED`, or from `CAPTURED` to `SETTLED`. Entry IDs are
`capture:<payment_ref>` and `settle:<payment_ref>`. A retry that finds an identical entry reports
success. A different entry under the same ID stops with an error. So a close that was interrupted
can simply run again.

**Why DynamoDB's request token is not enough.** `TransactWriteItems` accepts a
`ClientRequestToken`, but it only makes a repeat harmless for 10 minutes. A message redelivered
after a longer outage would count as a new request. SettleGuard does not rely on the token: the
conditions above check stored data, which does not expire.

## Layers

| Path | Holds | May depend on |
|---|---|---|
| `src/settleguard/domain` | Events, matcher, journal rules, errors | Standard library |
| `src/settleguard/application` | Use cases, ports, event encoding | `domain` |
| `src/settleguard/adapters` | DynamoDB and SQLite implementations of the ports | `application`, `domain` |
| `src/settleguard/synthetic` | Seeded data generator with an answer key | `domain` |
| `src/settleguard/entrypoints` | The benchmark command | All of the above |
| `infra/local` | Docker Compose file for DynamoDB Local | |

`uv run lint-imports` fails if an import points outwards, or if `domain` or `application` imports
`boto3`, `botocore` or `sqlite3`.

The use cases see three interfaces, `Ledger`, `FactStore` and `MessageQueue`, defined in
`application/ports.py`. Rules such as "a late fact is rejected" live in the use cases, not in the
database code. The tests in `tests/contract` run against each implementation of an interface,
including the in-memory ones used by fast tests. A replacement adapter has to pass the same tests,
and the existing use cases do not change. Milestone 2 adds two things beside them: an SQS handler,
because the local worker loop assumes a first-in, first-out queue, and a use case that posts a
window in parts. The rules for a single message are already separate from the loop, in
`handle_message`.

## Automated checks

GitHub Actions runs these on every pull request and on `main`:

| Check | What it covers |
|---|---|
| Lint, types and layers | Ruff with its security rules, formatting, strict mypy, import rules |
| Tests and proofs | Every test, including the replay and crash proofs, against DynamoDB Local. Fails below 95% coverage, branches included |
| Package installs without dev tools | The built wheel imports in a clean environment |
| Dependencies and workflows | Known vulnerabilities in locked packages, and unsafe workflow settings |
| CodeQL | Static security analysis of the Python code and the workflows |

The security checks also run weekly. The benchmark is not run there, because shared machines give
unreliable timings.

## Measured results

Local results. Not a measure of AWS throughput. One run of the default command on an Apple M3 Max
(14 CPUs), Python 3.13.18, DynamoDB Local 3.3.2:

| Stage | Rows | Handled | Seconds | Rate |
|---|---|---|---|---|
| Generate | 200,000 | 200,000 rows | 1.28 | 156,109 rows/s |
| Match, median of 3 | 200,000 | 200,000 rows | 1.24 | 161,134 rows/s |
| Record facts | 20,000 | 39,802 facts | 21.07 | 1,889 facts/s |
| Close and post | 20,000 | 38,590 entries | 24.12 | 1,600 entries/s |

Matching agreed with the answer key, the trial balance was zero in every currency, the ledger held
every entry the matcher's result calls for (38,590 of 38,590), and closing a 1,000-row window a
second time wrote 0 entries and added 0.

Matching is in memory. Recording and posting use a separate 20,000-row sample by default. A
separate run recorded and posted all 200,000 rows, and every check passed:

| Stage | Rows | Handled | Seconds | Rate |
|---|---|---|---|---|
| Record facts | 200,000 | 397,966 facts | 217.07 | 1,833 facts/s |
| Close and post | 200,000 | 385,944 entries | 267.54 | 1,443 entries/s |

Details and method:
[docs/benchmarks/milestone-1.md](docs/benchmarks/milestone-1.md).

### What DynamoDB Local cannot show

- It never raises transaction conflicts. The retry code is tested by injecting them into the client,
  not by real contention.
- Its speed says nothing about AWS throughput, latency, throttling or cost.

## Known limits

- **Refunds and chargebacks** are not handled. A negative row is reported as an exception. A refund
  line that shares the original row's reference makes the two rows differ, so the group becomes one
  `duplicate_row` and the original payment is not settled.
- **Cross-window settlement** is not handled. A payment captured in one window and settled in
  another is an exception in both.
- **Completion relies on declared counts.** If a close event declares too few facts, whichever
  arrives after the window closes is rejected to the dead-letter list, so which one is left out
  depends on arrival order. If it declares too many, the window never closes. More stored facts than
  declared stops the window with nothing posted.
- **A payment reference reused across windows** for a different payment stops the second window
  when it tries to post it. Entries already posted for that window stay, its exceptions are not
  stored, its close event goes to the dead-letter list, and which window wins depends on which
  closed first.
- **Reused event IDs.** The order guarantee covers identical redeliveries. If two different facts
  in one window share an event ID, the first to arrive is kept and the second is dead-lettered.
  Event IDs are not checked across windows.
- **Size limits.** An amount beyond 10^15 minor units, an event or window ID over 128 bytes, a row
  reference over 256 bytes, or text that is not valid UTF-8 sends the message to the dead-letter
  list. Its window then waits for a fact that is not coming.
- **Unknown errors stop the worker.** A message is dead-lettered only for a listed permanent error,
  and only transaction conflicts and the AWS client's own temporary errors are retried. Anything
  else stops the worker until someone acts, because the local queue has no receive limit. One known
  case is a payment reference shared by thousands of rows in one window: the exception that lists
  them would exceed DynamoDB's 400 KB item limit.
- **The local queue** supports one consumer process at a time.
- **Exceptions are stored, not resolved.** Nothing acts on them yet.
- **Ledger reads scan the whole table.** They serve tests and checks, not production queries.

## Milestones

| | Scope | Status |
|---|---|---|
| 1 | Local core: matching, ledger, replay and crash proofs, benchmark | Built |
| 2 | AWS ingestion and posting with CDK | Not built |
| 3 | Exception handling with Amazon Bedrock, a policy check and human approval | Not built |
| 4 | LLM evaluation, failure drills, dashboards | Not built |

The design for milestone 1 is in
[docs/superpowers/specs](docs/superpowers/specs/2026-12-27-milestone-1-local-core-design.md).

## License

[MIT](LICENSE)
