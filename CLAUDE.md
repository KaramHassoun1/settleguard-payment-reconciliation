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
| `src/domain` | Events, matcher, journal rules, errors | Standard library |
| `src/application` | Use cases in `use_cases/`, ports, shared steps, event codec | `domain` |
| `src/adapters` | DynamoDB, SQS, S3 and SQLite implementations of the ports | `application`, `domain` |
| `src/synthetic` | Data generator | `domain` |
| `src/entrypoints` | Commands, Lambda handlers and wiring | all of the above |
| `infra/cdk` | The AWS stacks. Deployment only | `entrypoints.lambdas`: each `handler`, `settings` for the names of the environment variables, and `batch` for types |
| `infra/local` | DynamoDB Local | |

Dependencies point inwards only. `adapters` and `synthetic` do not import each other. `domain` and
`application` never import `boto3`, `botocore` or `sqlite3`, and do no I/O.

Only tests and the wiring modules build the adapters of `src/adapters`. The wiring modules are
`entrypoints/lambdas/*/wiring.py`, `entrypoints/bench/wiring.py` and
`entrypoints/aws_check/stack.py`. One in any other place needs an entry in `ignored_imports` in
`pyproject.toml`. The only other entry there is for the handler of `split_files`, which imports
`created_names`.

The packages in `entrypoints/lambdas`, one per function, do not import each other. What they share
is in `batch.py` and `settings.py` there. A contract in `pyproject.toml` lists them and fails for a
new one until it is added.

`lint-imports` enforces the import rules in `src` (not the I/O rule). A new package directly in
`src` must be added to `pyproject.toml` in four places: the build, the coverage source, the root
packages and the layers contract. `tests/unit/test_packages.py` fails until it is.

## New features

These rules apply SOLID to this code. `docs/architecture.md` gives the reasons, and lists what else
a new use case, adapter, command or function on AWS needs. A feature that changes the structure
updates that page.

- Write one class per use case, in a file of its own in `application/use_cases/`. The constructor
  takes its ports and other use cases, and calling the object runs it.
- Keep ports small, one per role, in `application/ports.py`. A use case takes only the roles it
  calls.
- Every adapter inherits each port it implements.
- Put a limit of a service in its adapter. A new limit in `application` is one of our own, and
  states its reason.
- Build the adapters of `src/adapters` only in a wiring module, never in a handler or a command.
- Give a new function on AWS a package in `entrypoints/lambdas` and a stack in `infra/cdk`. What it
  stores goes into the stack `storage`.
- Name everything on AWS `settleguard-<environment>-<purpose>`, in lower case with hyphens, through
  `PartStack.name`.
- Keep measuring, checking and reporting apart in a command, in a module each. Progress lines may
  stay with the measuring.
- Keep a step without ports of its own a function, like `match()`.
- Give every pattern and interface a purpose you can name. No microservices, no dependency injection
  framework, no interface or factory for everything.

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
