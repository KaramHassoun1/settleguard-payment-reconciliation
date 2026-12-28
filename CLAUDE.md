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
| `src/application` | Use cases, ports, event codec | `domain` |
| `src/adapters` | DynamoDB, SQS, S3 and SQLite implementations of the ports | `application`, `domain` |
| `src/synthetic` | Data generator | `domain` |
| `src/entrypoints` | Commands and Lambda handlers | all of the above |
| `infra/cdk` | The AWS stacks. Deployment only | `entrypoints.lambdas`, for the handler names |
| `infra/local` | DynamoDB Local | |

Dependencies point inwards only. `adapters` and `synthetic` do not import each other. `domain` and
`application` never import `boto3`, `botocore` or `sqlite3`, and do no I/O. Only `entrypoints` and
tests choose concrete adapters.

`lint-imports` enforces the import rules (not the I/O rule). A new package in `src` must be added to
`pyproject.toml` in four places: the build, the coverage source, the root packages and the layers
contract. `tests/unit/test_packages.py` fails until it is.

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
