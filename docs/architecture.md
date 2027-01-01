# Architecture

How the code is divided, and why. What the system does is in the [README](../README.md). The reasons
behind the matching, the posting and the limits on AWS are in the designs of
[milestone 1](design/milestone-1-local-core.md) and
[milestone 2](design/milestone-2-aws-ingestion.md), which keep the names and the structure of their
time.

## Layers

```mermaid
flowchart TD
    CDK["infra/cdk"] -->|"handlers"| EDGE
    CDK -->|"names of environment variables"| SETTINGS
    subgraph ENTRY["src/entrypoints"]
        EDGE["Lambda handlers and commands"] -->|"get what they work on from"| WIRING["Wiring"]
        WIRING -->|"of the functions"| SETTINGS["lambdas/settings.py"]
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
behind them. Outside wiring, one module in `src` imports from `src/adapters`: the handler of
`split_files` uses `created_names` of `adapters/s3/files.py`, which reads the message format of S3.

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

**Wiring in modules of its own.** The `wiring.py` of each function, `entrypoints/bench/wiring.py`
and `entrypoints/aws_check/stack.py` are the only modules in `src` that build the adapters of
`src/adapters`. A function on AWS builds its use case at the first call and keeps it for the life of
the process. The benchmark builds its use cases itself, in `stages.py`, `measure.py` and `late.py`,
on the stores that its wiring gives it. It also keeps a sender of its own in `stages.py`, which holds
the messages in memory in place of a queue. `stack.py` also reads the outputs, the metrics and the
leftovers of a stack, because that takes AWS clients too. Rejected: a framework for dependency
injection. The wiring is a few dozen lines of constructor calls, and mypy checks them.

**Measuring, checking and reporting apart.** Both commands have a module for each. The checks take a
ledger and what is expected of it, so they can be called without a run. The report is made when the
run is over. Lines about its progress come from the measuring. Rejected: all three in one module,
which is what they were.

**One package per function.** Each function has a package in `entrypoints/lambdas`, with a
`handler.py` and a `wiring.py`. Two modules next to them serve all functions: `batch.py` handles the
messages of a call one by one, and `settings.py` names the environment variables. So a function
loads only its own use cases and adapters, and a new one does not change the others. The import
contract "Functions do not depend on each other" keeps them apart, and fails for a package that it
does not list. Rejected: one module with all handlers and one with their wiring, which is what they
were. Each function then loaded the code of all three.

**One system, three functions.** `RecordEvents` and `PostParts` work on one table, and a part can
only be posted once its window is frozen. All three functions share the rules for dead letters. Each
has limits, settings and permissions of its own, but all get the whole of `src` as their code and
are deployed together. Rejected: microservices. With a store for each, the facts and the state of a
window would have to be copied over the network before a part can be posted.

## Stacks on AWS

The system is five stacks for each environment, called `settleguard-<environment>-<part>`. Each is a
module in `infra/cdk/settleguard_infra`:

| Stack | Holds | Needs |
|---|---|---|
| `settleguard-dev-alerts` | The topic for the alerts, with the email address | |
| `settleguard-dev-storage` | The table | |
| `settleguard-dev-post-parts` | The function, its role and log group, the parts queue, its dead-letter queue and the alarm | The table and the alert topic |
| `settleguard-dev-record-events` | The same, with the events queue | The table, the parts queue and the alert topic |
| `settleguard-dev-split-files` | The same, with the files queue. Also the inbox, and the function that empties it when the stack is deleted | The events queue, its dead-letter queue and the alert topic |

A sixth stack, `settleguard-budget`, holds the budget. It is there once for the whole account, and
stays when the system is deleted.

All five are a `PartStack`, from `part.py`, which sets their name and their tags. The three with a
function are built with `worker.py`, and `system.py` passes each stack what it needs. Each function
needs something of the one above it, so the stacks are created in this order and deleted the other
way round. The pattern `"settleguard-dev-*"` stands for all five in `cdk deploy` and `cdk destroy`.
If one stack fails, the command stops there, and running it again goes on from there.

**Environments.** `-c env=<name>` says which environment to describe, and without it that is `dev`,
the only one so far. To add one, put its name in `ENVIRONMENTS` in `system.py`. Before that, settle
two things that `dev` does not need:

- **Limits of the account.** Environments in one account share its limit on functions that run at
  once, which can be 10 in a new account. One environment already uses 10.
- **Protection.** Deleting an environment deletes its table, on purpose. An environment with data to
  keep needs another rule for `storage`.

**A stack per function.** What changes together is in one place. A queue, for example, hides a
message for six times the time limit of its function. A new function is a new module and a few lines
in `system.py`. Rejected: stacks by type, for storage, queues and functions. A new function would
change two of them, and these two would have to share the time limits. That division fits where
different teams own the parts. CloudFormation advises to [divide by lifecycle and
ownership](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/best-practices.html#organizingstacks).

**The table apart from the functions.** Moving or renaming the code of a function never replaces the
table. AWS advises to
[keep data in a separate stack](https://docs.aws.amazon.com/cdk/v2/guide/best-practices.html#best-practices-apps-separate),
which can then be protected when the rest is deleted. The alerts are apart because every function
has an alarm that uses the topic.

The inbox is not with the table. The bucket names the queue, and the function names the bucket, so
in two stacks they would wait for each other, which the CDK refuses.

**Separate stacks and not nested ones.** Until 2026-12-31 the parts were nested in one stack.
CloudFormation makes up the name of a nested stack and ends it with random characters, so the name
could not say which part of which environment it is. The price of separate stacks:

- `cdk deploy` asks once for each stack. Whoever stops half way has some stacks and not the others.
- A stack imports what it needs from another by a fixed name. CloudFormation refuses to delete or
  replace what is imported, such as the table or a queue, until nobody imports it. The setting
  `defaultCrossStackReferences` in `infra/cdk/cdk.json` keeps this strict on purpose.
- The AWS check has to read the outputs of several stacks.
- The tests have to join the templates, in `tests/infra/synthesized.py`.

**Names.** Everything is called `settleguard-<environment>-<purpose>`, in lower case with hyphens:
the table `settleguard-dev-ledger`, for example, or the queue `settleguard-dev-files-queue`. A
function is called like its stack. S3 adds the account and the Region to the name of the inbox, and
so [reserves it for the account](https://docs.aws.amazon.com/AmazonS3/latest/userguide/gpbucketnamespaces.html),
in every Region but Bahrain and the UAE. A test lists every name.

- **Environment before purpose:** lists in the console sort by environment, and one prefix finds all
  that belongs to it.
- **Hyphens and not underscores:** buckets and stacks may not have underscores.
- **Names of our own:** otherwise CloudFormation makes them from the name of the stack, the ID in the
  code and random characters, and shortens them, which cut off the environment of one function.

The guide of the CDK
[advises against names of our own](https://docs.aws.amazon.com/cdk/v2/guide/best-practices.html#best-practices-apps-names),
for two reasons. A name exists once in an account and Region, so an environment can too. And
CloudFormation cannot replace a resource with such a name. A change that needs a new one fails, until
the name is changed too. For the table that is welcome: it cannot be swapped for an empty one
unnoticed.

**Decide where a resource goes before it is deployed.** If a stack is renamed later, the next
deployment makes a new one, and the old one stays until somebody deletes it. If a resource moves to
another stack, the old one has to be deleted before the new one can have its name. The messages in a
queue, the files in the inbox or the rows of the table would be lost.

**Not a way to handle more load.** How much runs at once is set by the `max_concurrency` of each
function, 10 in total, and by the number of parts that a window is split into.

## Adding something

The rules are in [CLAUDE.md](../CLAUDE.md#new-features). These places are easy to miss:

- **A use case** that takes a store in several roles gets a builder in `tests/assembly.py`.
- **An adapter** for a store or a local queue gets an in-memory version in `tests/fakes.py`, and
  tests in `tests/contract` that run against both. The adapters for SQS and S3 are tested against
  `moto` instead, in `tests/integration`.
- **A command** is a package in `entrypoints` with a `__main__.py`. Add it to
  `tests/integration/test_commands.py`, and to the import of the built wheel in
  `.github/workflows/ci.yml`.
- **A function on AWS** needs an entry in several places:
  - in `src/entrypoints/lambdas`, a package with `handler.py` and `wiring.py`, and the names of new
    environment variables in `settings.py`
  - in `pyproject.toml`, a place in the contract "Functions do not depend on each other"
  - in `infra/cdk/settleguard_infra`, a module with its stack, built with `worker.py`. What it
    stores goes into `storage.py`.
  - in `system.py`, the stack
  - in `entrypoints/aws_check/stack.py`, its stack in `OUTPUTS`, and the output with the URL of its
    dead-letter queue in `DEAD_LETTER_OUTPUTS` too, or the AWS check does not look at that queue
  - a `max_concurrency` within the 10 for all functions. The present three use all of them, so one
    has to give some up.
  - in `.github/workflows/ci.yml`, its handler in the import of the built wheel
  - in `tests/infra/test_system_stack.py`, its line in `STACKS`, its names in `NAMES`, its rights,
    settings and environment, its output, and the numbers of functions and queues
  - in `tests/integration/test_lambda_wiring.py`, `NEEDED`, and `QUEUES` if it adds a queue
  - in `tests/integration/test_aws_check.py`, `STACKS`, `DEAD_LETTERS`, and the seconds that a look
    at all dead-letter queues takes in one test
  - in `tests/infra/test_permissions.py`, its calls to the table, if it makes any
  - in `tests/unit/test_runtime_imports.py`, the list of functions

  A check fails if one of these places is forgotten, except for three: `ci.yml`,
  `test_permissions.py` and `test_runtime_imports.py`.
