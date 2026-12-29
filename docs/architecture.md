# Architecture

How the code is divided, and why. What the system does is in the [README](../README.md). The reasons
behind the matching, the posting and the AWS stack are in the designs of
[milestone 1](design/milestone-1-local-core.md) and
[milestone 2](design/milestone-2-aws-ingestion.md), which keep the names of their time.

## Layers

```mermaid
flowchart TD
    CDK["infra/cdk"] -->|"handler names"| EDGE
    CDK -->|"names of environment variables"| WIRING
    subgraph ENTRY["src/entrypoints"]
        EDGE["Lambda handlers and commands"] -->|"get what they work on from"| WIRING["Wiring"]
    end
    EDGE --> SYNTHETIC["src/synthetic: data generator"]
    EDGE -->|"call"| USECASES
    WIRING -->|"builds"| ADAPTERS["src/adapters: DynamoDB, SQS, S3, SQLite"]
    WIRING -->|"builds"| USECASES
    subgraph APP["src/application"]
        USECASES["Use cases and shared steps"] --> PORTS["Ports"]
    end
    ADAPTERS -->|"inherit"| PORTS
    APP --> DOMAIN["src/domain: events, matcher, journal rules, errors"]
    ADAPTERS --> DOMAIN
    SYNTHETIC --> DOMAIN
```

An arrow means that one side imports the other. Only the main imports are shown. No arrow leads from
the application to an adapter: a use case knows its ports, and whoever builds it decides what is
behind them. Outside wiring, one module in `src` imports from `src/adapters`: `lambdas` uses
`created_names` of `adapters/s3/files.py`, which reads the message format of S3.

The table of what each layer may import is in [CLAUDE.md](../CLAUDE.md#layers). `lint-imports`
checks it for the packages in `src`.

## Ports

A port is an interface to the outside world that stands for one role. All are in
`application/ports.py`.

| Port | For | Used by | Implemented by |
|---|---|---|---|
| `FactRecorder` | Adding a fact to an open window | `RecordFact` | `DynamoFactStore` |
| `WindowState` | Counting the facts of a window, closing it, and whether it is closed | `CloseWindow`, `CloseInParts`, `PostPart` | `DynamoFactStore` |
| `FactReader` | Reading the facts of a window or a part | `CloseWindow`, `PostPart` | `DynamoFactStore` |
| `PartProgress` | Which parts are posted | `CloseInParts`, `PostPart`, the AWS check | `DynamoFactStore` |
| `JournalWriter` | Posting an entry | `CloseWindow`, `PostPart` | `DynamoLedger` |
| `ExceptionWriter` | Storing an exception | `CloseWindow`, `PostPart` | `DynamoLedger` |
| `LedgerReader` | Reading everything back | The benchmark, the AWS check and tests. No use case | `DynamoLedger` |
| `MessageSender` | Sending messages to one queue | `SplitFile`, `CloseInParts`, `DeliverEvent`, `DeliverPart` | `SqsSender`, and a list in memory in the benchmark |
| `FileStore` | Reading a file line by line | `SplitFile` | `S3Files` |
| `MessageQueue` | Receiving messages and releasing them | `DrainQueue` | `SqliteQueue` |

`tests/fakes.py` holds in-memory versions of all but `FileStore`. The tests in `tests/contract` run
against each implementation of the fact store, the ledger and the queue.

## Use cases

Each is a class in a file of its own in `application/use_cases`.

| Use case | What it does | Calls |
|---|---|---|
| `RecordFact` | Stores a fact, and rejects a late one | |
| `CloseWindow` | Freezes a window and posts all of it | |
| `CloseInParts` | Freezes a window and sends a message for each part that is not posted yet | |
| `PostPart` | Posts one part of a frozen window | |
| `SplitFile` | Sends every line of a file that is not blank as a message | |
| `HandleEvent` | Reads an event and passes it on | `RecordFact`, and `CloseWindow` or `CloseInParts` |
| `DeliverEvent` | Decides whether the message of an event is done, waits or is set aside | `HandleEvent` |
| `DeliverPart` | Decides whether the message of a part is done or is set aside | `PostPart` |
| `DrainQueue` | Takes messages from the local queue until nothing more can be done | `HandleEvent` |

| Where | Starts with | Closes a window with |
|---|---|---|
| `SplitFiles` on AWS | `SplitFile` | |
| `RecordEvents` on AWS | `DeliverEvent` | `CloseInParts` |
| `PostParts` on AWS | `DeliverPart` | |
| Local worker | `DrainQueue` | `CloseWindow` |
| Benchmark | `RecordFact`, `PostPart` and both ways to close, without a queue | Either |

No command starts the local worker. The tests build it, in `tests/assembly.py` and
`tests/proofs/crash_worker.py`. The AWS check runs no use case. It uploads files to a deployed stack
and reads what the stack stored.

## Decisions

**Ports by role.** The constructor of a use case shows what it may touch. Rejected: one port per
store. There was a `Ledger` with 5 methods and a `FactStore` with 8, and no use case called more
than 2 of the first or 4 of the second.

**One adapter, several roles.** `DynamoFactStore` and `DynamoLedger` are one class each, and wiring
passes the same object for each role. Adding a fact checks a gate item that closing the window
writes, so both have to know these items, and the reader of the ledger has to understand what the
writers store. Rejected: one class per port, which would spread the format of the items over several
classes.

**Adapters inherit their ports.** The first line of the class says which roles it plays. Strict mypy
reports a method with the wrong types in the class itself, and a missing method where the adapter is
built. The second check is needed, because a port method that was forgotten would return `None` at
run time. Rejected: matching by structure only, where the class does not name its ports and a
mistake shows only where it is passed on. Also rejected: `abc`, which needs a mark on every method
and repeats at run time what mypy has checked.

**A use case is an object that is called.** The constructor takes what stays the same, and the call
takes what changes, such as an event, a part or the body of a message. Rejected: functions that take
every port on each call, so that `HandleEvent` would have to pass on ports that only closing needs.

**Shared steps stay functions.** `freeze` and `post_matches` each serve two use cases, which pass
them their ports. A class would have nothing to keep between two calls. `match` is one pure
function, because its result must depend on the set of facts and nothing else.

**Two ways to close a window.** `CloseWindow` posts everything in one go, for a worker without a
time limit. `CloseInParts` is for a function, which has one. `HandleEvent` calls whichever it was
given and does not know which, so it needs the ports of neither. This is the only place where one
use case can stand in for another, and the reason is that time limit.

**The limits of a service live in its adapter.** SQS allows a delay of 900 seconds, and `SqsSender`
shortens a longer one. `deliver_event.py` also holds 900 seconds, but as a rule of ours: the longest
time between two looks at a window. A close event is set aside if facts are still missing after 100
waits, which is a constant of its own, `MAX_WAITS`. 100 waits of up to 900 seconds come to about 24
hours. The dead letter names that time, so it must not depend on the adapter.

The size and the characters that `messages.py` allows in a message are also our rule. Rejected: a
method on `MessageSender` that tells whether a queue takes a text. Every sender would have to
implement that method, and only `SplitFile` needs the answer to choose between sending a line and
setting it aside.

**Wiring in modules of its own.** `entrypoints/lambda_wiring.py`, `entrypoints/bench/wiring.py` and
`entrypoints/aws_check/stack.py` are the only modules in `src` that build the adapters of
`src/adapters`. A function on AWS builds its use case at the first call and keeps it for the life of
the process. The benchmark builds its use cases itself, in `measure.py`, on the stores that its
wiring gives it. It also keeps a sender of its own there, which holds the messages in memory in
place of a queue. `stack.py` also reads the outputs, the metrics and the leftovers of a stack,
because that takes AWS clients too. Rejected: a framework for dependency injection. The wiring is a
few dozen lines of constructor calls, and mypy checks them.

**Measuring, checking and reporting apart.** Both commands have a module for each. The checks take a
ledger and what is expected of it, so they can be called without a run. The report is made when the
run is over. Lines about its progress come from the measuring. Rejected: all three in one module,
which is what they were.

**One package, three functions.** `RecordEvents` and `PostParts` work on one table, and a part can
only be posted once its window is frozen. All three functions share the rules for dead letters. Each
function gets the whole of `src`, and has its own handler, limits, settings and permissions.
Rejected: microservices. With a store for each, the facts and the state of a window would have to be
copied over the network before a part can be posted.

## Adding something

The rules are in [CLAUDE.md](../CLAUDE.md#new-features). These places are easy to miss:

- **A use case** that takes a store in several roles gets a builder in `tests/assembly.py`.
- **An adapter** for a store or a local queue gets an in-memory version in `tests/fakes.py`, and
  tests in `tests/contract` that run against both. The adapters for SQS and S3 are tested against
  `moto` instead, in `tests/integration`.
- **A command** is a package in `entrypoints` with a `__main__.py`. Add it to
  `tests/integration/test_commands.py`, and to the import of the built wheel in
  `.github/workflows/ci.yml`.
