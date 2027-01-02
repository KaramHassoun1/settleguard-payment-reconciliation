# SettleGuard

Reconciles payment provider settlement files against a double-entry ledger. The goal is proof that
it never double-posts.

Each milestone has a design document in `docs/design/`, named after the milestone. It is the authority
on what to build. Implementation plans are working notes: keep them in `.superpowers/`, which git
ignores.

## Rules

- Money is integer minor units, never floats. Debits always equal credits.
- Posting is idempotent through a DynamoDB conditional transaction.
- The LLM returns a reason code and evidence IDs, never an amount.
- No NAT Gateway, no always-on compute.

## Layers

| Path | Holds | May depend on |
|---|---|---|
| `src/domain/models` | Events, matcher, payment cards, journal rules, errors, event encoding | Standard library |
| `src/domain/ports` | The interfaces that the services need | `domain/models` |
| `src/domain/services` | One class for each use case, and the steps they share | `domain/ports`, `domain/models` |
| `src/adapters` | The ports, implemented on DynamoDB, SQS, S3 and SQLite, a package for each. `client` in one holds calls that its adapters share | `domain/ports`, `domain/models` |
| `src/config` | The settings, read from environment variables | `domain/models` |
| `src/synthetic` | Data generator | `domain/models` |
| `src/entrypoints` | Commands, Lambda handlers and wiring | All of the above |
| `infra/cdk` | The AWS stacks. Deployment only | `entrypoints/lambdas`: the module of each function, and `batch` for types. `config`, for the names of the environment variables |
| `infra/local` | DynamoDB Local | |

Dependencies point inwards only. `adapters`, `synthetic` and `config` do not import each other.
`domain` never imports `boto3`, `botocore` or `sqlite3`, and does no I/O. Within it, services may
import ports and models, and ports only models. An adapter imports ports and models, never a
service.

Only tests and the wiring modules build adapters. The wiring modules are
`entrypoints/lambdas/*/wiring.py`, `entrypoints/bench/wiring.py` and
`entrypoints/aws_check/stack.py`. One in any other place needs an entry in `ignored_imports` in
`pyproject.toml`. The only other entry there is for `split_files.py`, which imports
`list_created_file_names`.

The packages in `entrypoints/lambdas`, one per function, do not import each other. What they share
is in `batch.py` there. A contract in `pyproject.toml` lists them and fails for a new one until it
is added.

`lint-imports` enforces the import rules in `src`, and runs in the test suite too.
`tests/unit/test_import_rules.py` lists the standard modules that `domain` may import, none of which
does I/O. Ruff refuses `os.environ` and `os.getenv` outside `config`.

A new package directly in `src` must be added to `pyproject.toml` in four places: the build, the
coverage source, the root packages and the layers contract. `tests/unit/test_packages.py` fails
until it is.

## Names

A name has a subject, then the technology or the role if there is one, then its layer:

| What | Pattern | Example |
|---|---|---|
| Port | subject, role, `Port` | `FactReaderPort` |
| Service | subject, what is done, `Service` | `WindowClosingService` |
| Adapter | subject, technology, `Adapter` | `LedgerDynamoDbAdapter` |
| In-memory version, for tests | subject, `InMemoryAdapter` | `LedgerInMemoryAdapter` |
| What arrives | subject, what happened, `Event` | `PaymentCapturedEvent` |
| Error | subject, problem, `Error` | `PostingConflictError` |
| Model, enum | a noun with its subject, no suffix | `PaymentCard`, `CaseState` |

- A file is named after its main class, in snake case: `ledger_dynamodb_adapter.py`. DynamoDB is one
  word in a file name. `errors`, `events` and the files in `shared` hold several things, and keep a
  general name.
- A function starts with a verb. These have a fixed meaning: `get_` one that exists or has a
  default, `find_` one or None, `list_` several, `add_` a new one, `save_` create or replace,
  `send_` pass to a queue, `build_` make an object without I/O, `calculate_` work out a value. Steps
  of the business have verbs of their own, such as `post_`, `settle_`, `flag_`, `close_`, `open_`,
  `match_`, `split_`, `record_` and `deliver_`. A conversion is `<subject>_to_<form>` or
  `<subject>_from_<form>`.
- A yes-or-no function starts with `is_`, `has_` or `can_`.
- What holds a service, a port or an adapter in `src` is named after its class:
  `fact_reader_port`. If there are two of one port, the role comes first: `event_sender_port`.
- A unit is part of the name: `amount_minor`, `delay_seconds`. A collection is plural.
- No two classes share a name, and no concept has two. No `data`, `info`, `manager`, `helper` or
  `utils`. No abbreviations but `id`, `url`, `api` and `ref`, which is a reference to a payment.
- **Never rename what is stored or deployed without the owner's yes to that name.** It can break
  what reads it or destroy data. That is: the fields of events, window parts, waiting sections,
  journal entries and exceptions, which `asdict` writes into the table, the messages, the files and
  the ledger digest; the fields of the reports, which are keys in `docs/benchmarks`; event types,
  keys and attributes of the table; reason codes; environment variables; everything on AWS. An error
  that sets a message aside is named in its dead letter.
- A rename is a commit of its own, without a change in behaviour.

## Concepts

One name for each, in code and in documents:

| Concept | Meaning |
|---|---|
| Payment | One sale to a customer, known by its `payment_ref` |
| Capture | A payment in our own books. Documents for people also say sale |
| Settlement row | What the provider claims to have paid for one payment, with its fee. Not trusted |
| Fact | A capture or a settlement row |
| Evidence | The window and the event ID that name one fact |
| Window | The facts that are reconciled together. A close event says how many to expect |
| Window part | A share of a closed window that one call can post |
| Payment card | What is known of one payment across all windows, and the only place that decides about it |
| Early row | A settlement row that came before its capture, and is kept until that arrives |
| Waiting section | One of 16 shares of the list of payments that have no row yet |
| Journal entry | A balanced posting to the ledger, for a capture or a settlement |
| Exception | A fact that does not fit, or a payment that waited too long, with a reason and its evidence |
| Case | Exceptions of one window that look alike, which a person decides about together |
| Proposal | The cause that the model names for a case, with quotes. Never an amount |
| Notice | A message of the provider in plain text. Data, never an instruction |
| Dead letter | A message that is set aside with its reason |

## New features

These rules apply SOLID to this code. `docs/architecture.md` gives the reasons, and lists what else
a new service, adapter, command or function on AWS needs. A feature that changes the structure
updates that page.

- Write one service per use case, a class in a file of its own in `domain/services/`. The
  constructor takes its ports and other services, and its one public method runs it.
- Keep ports small, one per role, each in a file of its own in `domain/ports/`. A service takes only
  the roles it calls. The types that a port takes and returns are models.
- Every adapter inherits each port it implements.
- Put a limit of an external system in its adapter. A new limit in `domain` is one of our own, and
  states its reason.
- Give a new technology a package in `adapters`. Add a `client` to it if several adapters share
  calls.
- Read an environment variable only in `config`.
- Build adapters only in a wiring module, never in a handler or a command.
- Give a new function on AWS a package in `entrypoints/lambdas` and a stack in `infra/cdk`. What it
  stores goes into the stack `storage`.
- Name everything on AWS `settleguard-<environment>-<purpose>`, in lower case with hyphens, through
  `PartStack.name`.
- Keep measuring, checking and reporting apart in a command, in a module each. Progress lines may
  stay with the measuring.
- Keep a step without ports of its own a function. A rule that needs no port, like `match_window()`,
  belongs in `domain/models`. A step that services share is in `domain/services/shared`.
- Keep handlers thin: read the input, call a service, return the result.
- Never catch an error, log it and report success. A message that failed is tried again and then goes
  to a dead-letter queue, and only the failed messages of a batch come back.
- There are no HTTP endpoints. The first one brings a wrapper that all of them share, for sign-in,
  permissions, logging and status codes. An endpoint that declares no permission is refused.
- Give every pattern and interface a purpose you can name. No microservices, no dependency injection
  framework, no interface or factory for everything.

Build a feature from the inside out, each step with its tests: model, port, service with unit tests
on the fakes, adapter with contract tests, handler and wiring, stack, integration test.

## Checks

Python 3.13, managed by uv. The stack tests in `tests/infra` also need Node 22 or later. All must
pass; they are independent, so run them at the same time.

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy                      # strict, src, tests and infra/cdk
uv run lint-imports
uv run pytest -m "not db"
uv run pytest -m db -n 4         # needs DynamoDB Local
```

After a change in `infra/cdk`, also synthesize the stacks there. It needs no AWS account:

```sh
npm ci && npx cdk synth -q -c alert_email=alerts@example.com
```

CI runs all of this, plus coverage (95% minimum), a wheel install without dev tools,
`uv audit`, zizmor and CodeQL. See `.github/workflows`. A `noqa` needs a rule code and a reason.

Tests that need DynamoDB carry `@pytest.mark.db` and use their own uniquely named table. `moto`
imitates S3 and SQS inside the test process. No test should take over 20 seconds. Tests live in the
`tests` package.

## DynamoDB Local

```sh
docker compose -f infra/local/compose.yaml up -d
```

Image `amazon/dynamodb-local:3.3.2`, in memory, on `127.0.0.1:18000`.

## AWS

Tests and CI never use a real AWS endpoint or real credentials. Only the deploy commands and the AWS
check do, and only when the owner asks. The procedure is in `docs/aws.md`.

## Git

Work on a branch and open a pull request into `main`; never push to `main` directly. Merge once CI
passes. Commit messages use the `type: summary` form.
