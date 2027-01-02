# Architecture

How the code is divided, and why. What the system does is in the [README](../README.md). The reasons
behind the matching, the posting and the limits on AWS are in the designs of
[milestone 1](design/milestone-1-local-core.md),
[milestone 2](design/milestone-2-aws-ingestion.md) and, for late payments,
[milestone 3](design/milestone-3-late-payments.md). All three keep the names and the structure of
their time.

## Layers

```mermaid
flowchart TD
    CDK["infra/cdk"] -->|"handlers"| EDGE
    CDK -->|"names of environment variables"| CONFIG
    subgraph ENTRYPOINTS["src/entrypoints"]
        EDGE["Lambda handlers and commands"] -->|"get what they work on from"| WIRING["Wiring"]
    end
    WIRING -->|"of the functions"| CONFIG["src/config: settings"]
    EDGE --> SYNTHETIC["src/synthetic: data generator"]
    EDGE -->|"call"| SERVICES
    WIRING -->|"builds"| ADAPTERS
    WIRING -->|"builds"| SERVICES
    subgraph OUTSIDE["src/adapters: DynamoDB, SQS, S3, SQLite"]
        ADAPTERS["Adapters"] -->|"send their calls through"| CLIENTS["Clients"]
    end
    subgraph DOMAIN["src/domain"]
        SERVICES["Services: one for each use case, and shared steps"] --> PORTS["Ports"]
        PORTS --> MODELS["Models: events, matcher, payment cards, journal rules, errors"]
    end
    ADAPTERS -->|"inherit"| PORTS
    SYNTHETIC --> MODELS
    CONFIG --> MODELS
```

An arrow means that one side imports the other. Only the main imports are shown. No arrow leads from
the domain to an adapter: a service knows its ports, and whoever builds it decides what is behind
them. Outside wiring, one module in `src` imports from `src/adapters`: `split_files.py` uses
`list_created_file_names` of `adapters/s3/file_s3_adapter.py`, which reads the message format of S3.

The table of what each layer may import is in [CLAUDE.md](../CLAUDE.md#layers). `lint-imports`
checks it for the packages in `src`. Two rules need more than the imports between our packages, and
are checked elsewhere:

- **The domain does no I/O.** `tests/unit/test_import_rules.py` has the list of standard modules
  that it may import. Rejected: a list of what is forbidden, which misses every library that nobody
  thought of.
- **Only `config` reads environment variables.** Ruff refuses `os.environ` and `os.getenv` in any
  other place, tests aside.

## Ports

A port is an interface to the outside world that stands for one role. Each has a file of its own in
`domain/ports`. The types that they take and return are models.

| Port | For | Used by | Implemented by |
|---|---|---|---|
| `FactRecorderPort` | Adding a fact to an open window | `FactRecordingService` | `FactDynamoDbAdapter` |
| `WindowStatePort` | Counting the facts of a window, closing it, and whether it is closed | `WindowClosingService`, `WindowClosingInPartsService`, `WindowPartPostingService` | `FactDynamoDbAdapter` |
| `FactReaderPort` | Reading the facts of a window or a part | `WindowClosingService`, `WindowPartPostingService` | `FactDynamoDbAdapter` |
| `FactFinderPort` | Looking up facts of any window by their evidence | Tests. No service yet | `FactDynamoDbAdapter` |
| `WindowPartProgressPort` | Which parts are posted | `WindowClosingService`, `WindowClosingInPartsService`, `WindowPartPostingService`, the AWS check | `FactDynamoDbAdapter` |
| `PaymentCardPort` | Reading the card of a payment and writing a change of it | `PaymentReconciliationService`, `OverduePaymentService` | `LedgerDynamoDbAdapter` |
| `PaymentCardFinderPort` | Reading the cards of many payments at once | Tests. No service yet | `LedgerDynamoDbAdapter` |
| `EarlyRowPort` | Keeping rows that came before their capture | `PaymentReconciliationService` | `LedgerDynamoDbAdapter` |
| `ExceptionWriterPort` | Opening and closing an exception | `PaymentReconciliationService` | `LedgerDynamoDbAdapter` |
| `OpenExceptionPort` | Which exceptions are open and in no case | Tests. No service yet | `ExceptionDynamoDbAdapter` |
| `ExceptionFinderPort` | Reading many exceptions at once by their IDs | Tests. No service yet | `ExceptionDynamoDbAdapter` |
| `CaseAssignmentPort` | Putting an open exception into one case at most, and taking it out | Tests. No service yet | `ExceptionDynamoDbAdapter` |
| `WaitingListPort` | Which payments of a section have waited since a date | `OverdueSectionService` | `LedgerDynamoDbAdapter` |
| `CalendarPort` | The latest day that a day message has brought | `FactPostingService`, `DayStartService`, `DayStartInSectionsService` | `CalendarDynamoDbAdapter` |
| `NoticeRecorderPort` | Adding a notice of the provider | `NoticeRecordingService` | `NoticeDynamoDbAdapter` |
| `NoticeReaderPort` | Reading a notice by its ID, or the newest ones of some days | Tests. No service yet | `NoticeDynamoDbAdapter` |
| `LedgerReaderPort` | Reading everything back | The benchmark, the AWS check and tests. No service | `LedgerDynamoDbAdapter` |
| `MessageSenderPort` | Sending messages to one queue | `FileSplittingService`, `WindowClosingInPartsService`, `DayStartInSectionsService`, `EventDeliveryService`, `WindowPartDeliveryService` | `MessageSqsAdapter`, and a list in memory in the benchmark |
| `FileReaderPort` | Reading a file line by line | `FileSplittingService` | `FileS3Adapter` |
| `MessageQueuePort` | Receiving messages and releasing them | `QueueDrainingService` | `MessageSqliteAdapter` |

`tests/fakes.py` holds in-memory versions of all but `FileReaderPort`. The tests in `tests/contract`
run against each implementation of the fact store, the ledger with its cards, the exceptions, the
calendar, the notices and the queue.

## Services

Each is one use case: a class in a file of its own in `domain/services`.

| Service | What it does | Calls |
|---|---|---|
| `FactRecordingService` | Stores a fact, and rejects a late one | |
| `NoticeRecordingService` | Stores a notice, which belongs to no window | |
| `WindowClosingService` | Freezes a window, posts all of it and records it as one posted part | `FactPostingService` |
| `WindowClosingInPartsService` | Freezes a window and sends a message for each part that is not posted yet | |
| `WindowPartPostingService` | Posts one part of a frozen window | `FactPostingService` |
| `FactPostingService` | Reconciles every payment that some facts name, then flags those that are overdue already | `PaymentReconciliationService`, `OverduePaymentService` |
| `PaymentReconciliationService` | Handles everything that one window says about one payment | |
| `OverduePaymentService` | Flags a payment if it has waited too long | |
| `OverdueSectionService` | Flags the overdue payments of one section of the waiting list | `OverduePaymentService` |
| `DayStartService` | Stores the day and flags every section | `OverdueSectionService` |
| `DayStartInSectionsService` | Stores the day and sends a message for each section | |
| `FileSplittingService` | Sends every line of a file that is not blank as a message | |
| `EventHandlingService` | Reads an event and passes it on | `FactRecordingService`, `NoticeRecordingService`, `WindowClosingService` or `WindowClosingInPartsService`, `DayStartService` or `DayStartInSectionsService` |
| `EventDeliveryService` | Decides whether the message of an event is done, waits or is set aside | `EventHandlingService` |
| `WindowPartDeliveryService` | Decides whether the message of a part or a section is done or is set aside | `WindowPartPostingService`, `OverdueSectionService` |
| `QueueDrainingService` | Takes messages from the local queue until nothing more can be done | `EventHandlingService` |

| Where | Starts with | Closes a window with | Starts a day with |
|---|---|---|---|
| `SplitFiles` on AWS | `FileSplittingService` | | |
| `RecordEvents` on AWS | `EventDeliveryService` | `WindowClosingInPartsService` | `DayStartInSectionsService` |
| `PostParts` on AWS | `WindowPartDeliveryService` | | |
| Local worker | `QueueDrainingService` | `WindowClosingService` | `DayStartService` |
| Benchmark | `FactRecordingService`, `WindowPartPostingService`, `OverdueSectionService` and both ways to close and to start a day, without a queue | Either | Either |

No command starts the local worker. The tests build it, in `tests/assembly.py` and
`tests/proofs/crash_worker.py`. The AWS check runs no service. It uploads files to a deployed stack
and reads what the stack stored.

## Decisions

**Folders by role.** `domain` holds the models, the ports and the services, and `adapters` a package
for each technology. So the business logic is in one place, and the name of a folder says what it
holds. Until 2027-01-02 the ports and the use cases were a layer of their own, `application`, and
`domain` was what `domain/models` is now.

**Rules are models, as far as they need no port.** Matching, the journal and the steps of a card are
next to the types that they work on. An import contract keeps `domain/models` from using a port or a
service, so the code that decides what is posted cannot reach a database. Rejected: these rules
among the services, where nothing would keep a port away from them.

**A client only where several adapters share calls.** `adapters/dynamodb/client` holds the
transactions that are tried again and the reading of many items, and knows nothing of our items. S3
and SQS have one adapter each, which uses the boto3 client of `adapters/aws/client.py` as it is. So
does `sqlite`, with the driver of the standard library. Rejected: a general client for DynamoDB,
with methods such as `get_by_id`. It would hide the conditions of a write, and they are what
prevents posting twice.

**Names with a subject and a role.** `LedgerDynamoDbAdapter` says what it is about, which technology
it uses and what it is in this structure, so a name can be understood without opening its folder.
The rules and the list of concepts are in [CLAUDE.md](../CLAUDE.md#names). A rename stops at what is
stored: the fields of the events, for example, are attributes in the table. Rejected: short names
such as `Card`, `Part` or `Closing`, which need their module to be understood.

**Ports by role.** The constructor of a service shows what it may touch. Rejected: one port per
store. There was a `Ledger` with 5 methods and a `FactStore` with 8, and no service called more
than 2 of the first or 4 of the second.

**One adapter, several roles.** `FactDynamoDbAdapter` and `LedgerDynamoDbAdapter` are one class
each, and wiring passes the same object for each role. Adding a fact checks a gate item that closing
the window writes, so both have to know these items. A change of a card writes an entry, the waiting
list and exceptions in one transaction, and the reader of the ledger has to understand what the
writers store. Rejected: one class per port, which would spread the format of the items over several
classes. `CalendarDynamoDbAdapter` is a class of its own, because its item is in no transaction. So
is `NoticeDynamoDbAdapter`, because no other store touches its items. It keeps each notice in two,
one to find it by its ID and one by its day, and writes them in one transaction.
`ExceptionDynamoDbAdapter` is also a class of its own, although it marks the same items that
`LedgerDynamoDbAdapter` opens and closes. A mark is never in a transaction with a card, and whoever
works on cases gets no object that can post. Both take the format of the items from `items.py`.

**Formats of the items in `items.py`.** It says how entries, cards, exceptions, lines of the waiting
list and kept rows look in the table, which exceptions are in the index, and the fields of a capture
or a row, which the facts use too. Rejected: formats inside the adapters of the ledger and of the
facts, where the two would have to import them from each other and the transactions would be hidden
among them.

**An index for the open exceptions.** `open-exceptions` holds the exceptions that are open and in no
case, because only their items have the attribute that is its key. The write that opens an exception
puts it in, and the one that closes it or marks it with a case takes it out. The index has 16
sections, so that no single partition takes all writes of a large window, and it holds only the keys
of the items. It can lag behind the table, so a mark is decided by its conditions on the item.
Rejected: a scan, which would read and pay for the whole table to find a few items. Also rejected: a
list with items of its own, like the waiting list. It would not lag, but it takes a second write in
each transaction that opens or closes an exception, and a right to delete these items. Today only
lines of the waiting list can be deleted.

**One card for each payment, and one way to change it.** What later windows need to know of a
payment is on one item, its card. Rows that came before their sale are items of their own, and the
card notes their windows. Every step on it, such as posting, settling or flagging, is a
`PaymentChange`: the card as it was, the card as it will be, and perhaps an entry, an exception to
open and some to close. `PaymentCardPort.apply_payment_change` writes a change in one conditional
transaction, or nothing. The card is the first action of that transaction. After a refusal the
caller reads the card again, and AWS documents that while a transaction finishes, some of its items
can be read as new and others as old. If the entry of another writer refused the change, the card
could still be the old one, as if the two contradicted each other. With the card first, the write is
tried again until the card itself is no longer held. Rejected: a method of the port for each step,
which would put the rules of each step into every adapter. Also rejected: a second step for
leftovers, where two places would decide about one payment. The design compares [more
ways](design/milestone-3-late-payments.md#approaches).

**Changes are made in `domain` and written by the adapter.** The functions in
`domain/models/payment_card.py` take a card and an event, and for an approval its case and exception
too, and return the `PaymentChange`.
They refuse a step that the card does not allow, and an approval whose row does not add up to the
sale. The adapter turns the change into writes with their conditions, and decides nothing. So the
rules are tested without a database, and the adapter in memory does not repeat them. Rejected:
writes that express the rules as conditions of DynamoDB, which only a database could test.

**Adapters inherit their ports.** The first line of the class says which roles it plays. Strict mypy
reports a method with the wrong types in the class itself, and a missing method where the adapter is
built. The second check is needed, because a port method that was forgotten would return `None` at
run time. Rejected: matching by structure only, where the class does not name its ports and a
mistake shows only where it is passed on. Also rejected: `abc`, which needs a mark on every method
and repeats at run time what mypy has checked.

**A service is an object with one method.** The constructor takes what stays the same, and the
method takes what changes, such as an event, a part or the body of a message. The method says what
it does, so a call reads `window_closing_service.close_window(event)`. Rejected: calling the object
itself, as it was until 2027-01-02, where only the name of the variable says what happens. Also
rejected: functions that take every port on each call, so that `EventHandlingService` would have to
pass on ports that only closing needs.

**Shared steps stay functions.** `freeze_window` serves `WindowClosingService` and
`WindowClosingInPartsService`, and `change_card` serves `PaymentReconciliationService` and
`OverduePaymentService`, which pass them their ports. A class would have nothing to keep between two
calls. Posting the facts of a window needs other services and a setting, so it is a service itself,
`FactPostingService`, which `WindowClosingService` and `WindowPartPostingService` are given.
`match_payment`, which judges the rows of one window for one payment, is a pure function, because
its result must depend on those rows and the capture and nothing else. `match_window` is built on it
and decides one window by itself. The AWS check and the benchmark use it to work out what to expect.

**Two ways to close a window, and two to start a day.** `WindowClosingService` and `DayStartService`
do everything in one go, for a worker without a time limit. `WindowClosingInPartsService` and
`DayStartInSectionsService` send messages for a function, which has one. `EventHandlingService`
calls whichever it was given and does not know which, so it needs the ports of neither. These are
the two places where one service can stand in for another, and the reason is that time limit. Either
way the posted parts of a window are recorded: `WindowPartPostingService` records its own, and
`WindowClosingService` the whole window as a single one. So `has_all_parts` can tell from them
whether a window is posted whole. Rejected: only the way with messages, which would give the local
worker a queue of parts that it has no other use for.

**The limits of a service live in its adapter.** SQS allows a delay of 900 seconds, and
`MessageSqsAdapter` shortens a longer one. `event_delivery_service.py` also holds 900 seconds, but
as a rule of ours: the longest time between two looks at a window. A close event is set aside if
facts are still missing after 100 waits, which is a constant of its own, `MAX_WAITS`. 100 waits of
up to 900 seconds come to about 24 hours. The dead letter names that time, so it must not depend on
the adapter.

The size and the characters that `message.py` allows in a message are also our rule. Rejected: a
method on `MessageSenderPort` that tells whether a queue takes a text. Every sender would have to
implement that method, and only `FileSplittingService` needs the answer to choose between sending a
line and setting it aside.

**Wiring in modules of its own.** The `wiring.py` of each function, `entrypoints/bench/wiring.py`
and `entrypoints/aws_check/stack.py` are the only modules in `src` that build adapters. A function
on AWS builds its service at the first call and keeps it for the life of the process. The benchmark
builds its services itself, in `stages.py` and `late.py`, on the stores that its wiring gives it. It
also keeps a sender of its own in `stages.py`, which holds the messages in memory in place of a
queue. `stack.py` also reads the outputs, the metrics and the leftovers of a stack, because that
takes AWS clients too. Rejected: a framework for dependency injection. The wiring is a few dozen
lines of constructor calls, and mypy checks them.

**Measuring, checking and reporting apart.** Both commands have a module for each. The checks take a
ledger and what is expected of it, so they can be called without a run. The report is made when the
run is over. Lines about its progress come from the measuring. Rejected: all three in one module,
which is what they were.

**One package per function.** Each function has a package in `entrypoints/lambdas`, with a
`wiring.py` and a module named after the function, such as `post_parts.py`, which holds the handler.
`batch.py` next to them serves all functions and handles the messages of a call one by one.
`config/settings.py` names the environment variables. So a function loads only its own services and
adapters, and a new one does not change the others. The import contract "Functions do not depend on
each other" keeps them apart, and fails for a package that it does not list. Rejected: one module
with all handlers and one with their wiring, which is what they were. Each function then loaded the
code of all three.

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
| `settleguard-dev-storage` | The table and its index | |
| `settleguard-dev-post-parts` | The function, its role and log group, the parts queue, its dead-letter queue and the alarm | The table and the alert topic |
| `settleguard-dev-record-events` | The same, with the events queue. Also the daily schedule and its role | The table, the parts queue and the alert topic |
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

The daily schedule is in the stack of `record-events`, with the queue that it writes to. Its role
may only send to that queue and to its dead-letter queue. Rejected: a stack of its own, which would
import the queues of another one. Also rejected: the `Schedule` of the CDK, whose role gets more
than the right to send.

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

- **A service** that takes a store in several roles gets a builder in `tests/assembly.py`.
- **An adapter** for a store or a local queue gets an in-memory version in `tests/fakes.py`, and
  tests in `tests/contract` that run against both. The adapters for SQS and S3 are tested against
  `moto` instead, in `tests/integration`.
- **A command** is a package in `entrypoints` with a `__main__.py`. Add it to
  `tests/integration/test_commands.py`, and to the import of the built wheel in
  `.github/workflows/ci.yml`.
- **A function on AWS** needs an entry in several places:
  - in `src/entrypoints/lambdas`, a package with a module named after the function, and `wiring.py`
  - in `src/config/settings.py`, the names of new environment variables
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
