# Milestone 1: Local Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local reconciliation core that gives the same ledger for any event order, never double-posts after a crash, and is benchmarked on 200K rows.

**Architecture:** Events are recorded as immutable facts. When a window's close event finds every expected fact, a pure matcher produces matches and exceptions; matches post through a conditional DynamoDB transaction. The code follows clean architecture: a pure domain, use cases that depend only on ports, and replaceable adapters. A SQLite queue adapter stands in for SQS.

**Tech Stack:** Python 3.13, uv, boto3, DynamoDB Local 3.3.2 in Docker, SQLite (stdlib), pytest, pytest-xdist, Hypothesis, ruff, mypy, import-linter.

**Spec:** `docs/superpowers/specs/2026-12-27-milestone-1-local-core-design.md`

## Global Constraints

- Python `>=3.13,<3.14`, managed by uv. The only runtime dependency is `boto3`.
- Money is `int` minor units. `float` and `bool` are rejected with `TypeError`, including when parsed from JSON.
- Currencies: `USD`, `EUR`, `JPY`.
- DynamoDB Local image `amazon/dynamodb-local:3.3.2`, in memory, on `127.0.0.1:18000`. No real AWS endpoint or credentials anywhere.
- Dependencies point inwards only: `entrypoints` -> `adapters` -> `application` -> `domain`. `synthetic` imports `domain` only, and `adapters` never import it.
- `domain` and `application` never import `boto3`, `botocore` or `sqlite3`, and perform no I/O of their own. Only `entrypoints` and tests choose concrete adapters.
- `uv run lint-imports` enforces both rules and is part of every "run all checks" step.
- No wall-clock time or randomness in stored ledger data.
- All code passes `uv run ruff check .`, `uv run ruff format --check .` and `uv run mypy` (strict, on `src` and `tests`).
- Tests that need DynamoDB carry `@pytest.mark.db` and use their own uniquely named table, so they can run in parallel.
- Run the independent checks at the same time: ruff, mypy, `lint-imports`, `pytest -m "not db"`, and `pytest -m db -n 4`. No single test should take over 20 seconds.
- Work on branch `milestone-1-local-core`. Never push.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`.

## Review Focus

1. A new fact arrives after its window closed: rejected to the dead-letter list, ledger unchanged (Task 6).
2. A close event expects fewer facts than were recorded: the window stops with an error and posts nothing (Task 5).
3. The write succeeds but the response is lost: the retry reports success and there is one entry (Task 4).
4. A provider row is negative, such as a refund line: it becomes `amount_mismatch` and does not crash the window (Task 2).
5. The same payment reference is captured in two windows: the second stops with an error and the first entry is unchanged (Task 5).

## File Structure

```
settle-guard/
  src/settleguard/
    domain/                 business rules, standard library only
      refs.py               build and check payment references
      events.py             event types and validation
      matching.py           reason codes and the pure matcher
      journal.py            balanced entries, entry builders, trial balance
      digest.py             hash of a whole ledger
      errors.py             FactConflict, LateFact, WindowOverflow, PostingConflict
    application/            use cases, depend on domain and ports only
      ports.py              Ledger, FactStore and MessageQueue protocols
      codec.py              event JSON encoding
      windows.py            record facts, close windows
      worker.py             queue loop
    adapters/               the outside world
      dynamodb/client.py    client and table creation
      dynamodb/ledger.py    conditional posting
      dynamodb/facts.py     fact and window storage
      sqlite/queue.py       local at-least-once queue
    synthetic/generator.py  seeded events and the answer key
    entrypoints/bench.py    benchmark command
  infra/local/compose.yaml  DynamoDB Local
  tests/
    unit/                   domain, application and generator, no Docker
    contract/               one suite run against every adapter of a port
    integration/            DynamoDB-specific behaviour
    proofs/                 replay and crash
    fakes.py                in-memory ports
  docs/
```

`infra/` is deployment, `adapters/` is code that talks to external systems. Milestone 2 adds `infra/cdk/`, `adapters/sqs/` and Lambda handlers in `entrypoints/`; milestone 3 adds `adapters/bedrock/`. Do not create empty folders for them now.

---

### Task 1: Project setup, references and events

**Files:**
- Create: `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`, `CLAUDE.md`, `src/settleguard/__init__.py`, `src/settleguard/domain/refs.py`, `src/settleguard/domain/events.py`, `src/settleguard/application/codec.py`, and an `__init__.py` in each package
- Test: `tests/unit/test_refs.py`, `tests/unit/test_events.py`, `tests/unit/test_codec.py`

**Interfaces:**
- Produces:
  - `refs.make_ref(number: int) -> str`, `refs.is_valid_ref(ref: str) -> bool`
  - Frozen, slotted dataclasses in `events`:
    - `PaymentCaptured(event_id: str, window_id: str, payment_ref: str, amount_minor: int, currency: str, expected_fee_minor: int)`
    - `SettlementRow(event_id: str, window_id: str, payment_ref: str, gross_minor: int, fee_minor: int, net_minor: int, currency: str)`
    - `WindowClosed(event_id: str, window_id: str, expected_captures: int, expected_rows: int)`
  - `events.Event` (union of the three)
  - `codec.to_json(event: Event) -> str`, `codec.from_json(text: str) -> Event`

- [ ] **Step 1: Set up the project.** Create the branch, then `pyproject.toml` with the `uv_build` backend, `boto3`, and a dev group of pytest, pytest-xdist, hypothesis, ruff, mypy, import-linter and `boto3-stubs[dynamodb]`. Register the `db` marker. Configure import-linter with the two dependency rules from Global Constraints, adding each package to the contract in the task that creates it. Prove it works by adding `import boto3` to a domain file, seeing `lint-imports` fail, and removing it. `CLAUDE.md` holds the spec's four rules, the layer map and dependency rule, the check commands from Global Constraints, how to start DynamoDB Local, and links to the spec and plan. Commit `.claude/settings.json` too.

- [ ] **Step 2: Write the failing tests**

```python
def test_ref_round_trip():
    ref = make_ref(42)
    assert ref.startswith("PAY-0000000042-") and len(ref) == 17
    assert is_valid_ref(ref)

@given(st.integers(0, 9_999_999_999), st.integers(4, 13), st.integers(1, 9))
def test_any_single_digit_change_is_detected(number, pos, delta):
    ref = make_ref(number)
    changed = str((int(ref[pos]) + delta) % 10)
    assert not is_valid_ref(ref[:pos] + changed + ref[pos + 1:])

@pytest.mark.parametrize("bad", [10.0, True, "10", None])
def test_money_must_be_int(bad):
    with pytest.raises(TypeError):
        PaymentCaptured("c1", "w1", make_ref(1), bad, "USD", 0)

def test_json_float_is_rejected():
    text = to_json(PaymentCaptured("c1", "w1", make_ref(1), 1000, "USD", 30))
    with pytest.raises(TypeError):
        from_json(text.replace("1000", "1000.0"))
```

Also test: `from_json(to_json(e)) == e` for each event type; `PaymentCaptured` raises `ValueError` for an invalid reference, an amount of 0 or less, a fee below 0 or above the amount, and currency `GBP`; `SettlementRow` accepts a garbled reference, negative amounts and any three-letter uppercase currency; `WindowClosed` raises `ValueError` for negative counts; empty `event_id` or `window_id` raises `ValueError`.

- [ ] **Step 3: Run them.** `uv run pytest -q`. Expected: import errors.

- [ ] **Step 4: Implement `refs.py`, `events.py` and `codec.py`.** The check is `98 - (number * 100) % 97`, zero-padded to two digits; a reference is valid only when its check digits equal the ones `make_ref` produces, so the aliases `00`, `01` and `99` are rejected. Require the exact pattern `PAY-\d{10}-\d{2}` in ASCII digits. JSON has a `type` field and sorted keys.

- [ ] **Step 5: Run all checks.** Expected: pass.

- [ ] **Step 6: Commit** `feat: add project setup, payment references and events`

---

### Task 2: Matcher

**Files:**
- Create: `src/settleguard/domain/matching.py`
- Test: `tests/unit/test_matching.py`

**Interfaces:**
- Consumes: Task 1 types and `make_ref`, `is_valid_ref`
- Produces:
  - `ReasonCode(StrEnum)`: `garbled_reference`, `missing_in_ledger`, `duplicate_capture`, `duplicate_row`, `currency_mismatch`, `amount_mismatch`, `fee_mismatch`, `missing_in_settlement` (members in upper case)
  - `ReconException(window_id: str, reason: ReasonCode, evidence_ids: tuple[str, ...])`, with evidence sorted, and property `exception_id: str` equal to `f"{window_id}:{reason}:{first 16 hex of sha256('\n'.join(evidence_ids))}"`
  - `Match(capture: PaymentCaptured, row: SettlementRow)`
  - `MatchResult(postable_captures: tuple[PaymentCaptured, ...], matches: tuple[Match, ...], exceptions: tuple[ReconException, ...])`
  - `match(captures: Iterable[PaymentCaptured], rows: Iterable[SettlementRow]) -> MatchResult`

- [ ] **Step 1: Write the failing tests.** One capture is `c1`: 1000 USD, expected fee 30. One row is `r1`: gross 1000, fee 30, net 970.

| Test | Change | Expected exceptions (reason, evidence) | Matches |
|---|---|---|---|
| clean | none | none | `c1`/`r1` |
| garbled | bad check digits | `garbled_reference (r1)`, `missing_in_settlement (c1)` | none |
| unknown | valid ref, no capture | `missing_in_ledger (r1)`, `missing_in_settlement (c1)` | none |
| no row | row removed | `missing_in_settlement (c1)` | none |
| currency | row is EUR | `currency_mismatch (c1, r1)` | none |
| gross | gross 1100, net 1070 | `amount_mismatch (c1, r1)` | none |
| bad net | net 960 | `amount_mismatch (c1, r1)` | none |
| refund line | gross -1000, fee 0, net -1000 | `amount_mismatch (c1, r1)` | none |
| fee | fee 40, net 960 | `fee_mismatch (c1, r1)` | none |
| identical rows | `r1`, `r2`, `r3` | `duplicate_row (r1, r2)`, `duplicate_row (r1, r3)` | `c1`/`r1` |
| differing rows | `r2` has fee 40, net 960 | `duplicate_row (c1, r1, r2)` | none |
| two captures | `c2` has the same ref | `duplicate_capture (c1, c2, r1)` | none |

`postable_captures` holds `c1` in every case except the last, where it is empty.

```python
@given(windows(), st.randoms())
def test_order_never_matters(window, rng):
    captures, rows = window
    expected = match(captures, rows)
    rng.shuffle(captures); rng.shuffle(rows)
    assert match(captures, rows) == expected
```

`windows()` draws up to 12 captures and 12 rows from only 4 reference numbers, so collisions are common. Also assert as properties: every row appears in a match or an exception, and no reference appears in two matches.

- [ ] **Step 2: Run them.** `uv run pytest tests/unit/test_matching.py -q`. Expected: import errors.

- [ ] **Step 3: Implement `match`.** Follow the check order in the spec's Matching section. Raise `ValueError` if inputs span more than one window. Sort outputs by event ID or exception ID.

- [ ] **Step 4: Run all checks.** Expected: pass.

- [ ] **Step 5: Commit** `feat: add deterministic matcher`

---

### Task 3: Seeded generator

**Files:**
- Create: `src/settleguard/synthetic/generator.py`
- Test: `tests/unit/test_generator.py`

**Interfaces:**
- Consumes: Tasks 1 and 2
- Produces:
  - `Dataset(captures: tuple[PaymentCaptured, ...], rows: tuple[SettlementRow, ...], close: WindowClosed, answer_key: frozenset[ReconException])`, with method `events() -> list[Event]`
  - `generate(seed: int, rows: int, window_id: str = "w1", first_ref: int = 1) -> Dataset`

- [ ] **Step 1: Write the failing tests**

```python
def test_same_seed_same_data():
    assert generate(7, 500) == generate(7, 500)
    assert generate(7, 500) != generate(8, 500)

@pytest.mark.parametrize("seed", range(20))
def test_matcher_agrees_with_answer_key(seed):
    data = generate(seed, 500)
    assert len(data.rows) == 500
    result = match(data.captures, data.rows)
    assert frozenset(result.exceptions) == data.answer_key
    assert {e.reason for e in data.answer_key} == set(ReasonCode) - {ReasonCode.DUPLICATE_CAPTURE}
```

Also test: `rows < 20` raises `ValueError`; the close event's counts equal the lengths; all event IDs are unique; all three currencies appear.

- [ ] **Step 2: Run them.** Expected: import errors.

- [ ] **Step 3: Implement `generate`.** Use one `random.Random(seed)`. Emit each of the seven exception scenarios once, then draw scenarios with 93% clean and 1% for each exception, until exactly `rows` rows exist. Draw the duplicate scenario (two identical rows) only when two rows remain. Build the answer key from the scenario, never by calling `match`. Shuffle captures and rows. Garble a reference by changing one digit. Fees are `amount * 29 // 1000 + 30`, capped at the amount; amounts are 100 to 500,000.

- [ ] **Step 4: Run all checks.** Expected: pass.

- [ ] **Step 5: Commit** `feat: add seeded generator with labelled exceptions`

---

### Task 4: Journal and DynamoDB ledger

**Files:**
- Create: `infra/local/compose.yaml`, `src/settleguard/domain/journal.py`, `src/settleguard/domain/digest.py`, `src/settleguard/domain/errors.py`, `src/settleguard/application/ports.py`, `src/settleguard/adapters/dynamodb/client.py`, `src/settleguard/adapters/dynamodb/ledger.py`, `tests/conftest.py`, `tests/fakes.py`
- Test: `tests/unit/test_journal.py`, `tests/contract/test_ledger_contract.py`, `tests/integration/test_dynamodb_ledger.py`

**Interfaces:**
- Consumes: Tasks 1 and 2
- Produces:
  - `journal.Line(account: str, side: Literal["D", "C"], amount_minor: int, currency: str)`
  - `journal.Entry(entry_id: str, payment_ref: str, kind: Literal["capture", "settlement"], evidence_ids: tuple[str, ...], lines: tuple[Line, ...])`
  - `journal.capture_entry(c: PaymentCaptured) -> Entry`, `journal.settlement_entry(m: Match) -> Entry`
  - `journal.trial_balance(entries: Iterable[Entry]) -> dict[tuple[str, str], int]`, keyed by (account, currency), debits positive
  - `digest.ledger_digest(entries: Iterable[Entry], statuses: Mapping[str, str], exceptions: Iterable[ReconException]) -> str`
  - `errors.FactConflict`, `errors.LateFact`, `errors.WindowOverflow`, `errors.PostingConflict` (all `Exception`)
  - `ports.PostResult(StrEnum)`: `POSTED`, `ALREADY_POSTED`
  - `ports.Ledger(Protocol)`: `post(entry: Entry) -> PostResult`, `entries() -> list[Entry]`, `payment_statuses() -> dict[str, str]`, `put_exception(e: ReconException) -> None`, `exceptions() -> list[ReconException]`
  - `client.make_client(endpoint: str = "http://127.0.0.1:18000", max_connections: int = 32) -> DynamoDBClient`, `client.create_table(client, name: str) -> None`
  - `adapters.dynamodb.ledger.DynamoLedger(client, table: str, hook: Callable[[str], None] = no-op)`, implementing `Ledger`
  - `tests.fakes.InMemoryLedger()`, implementing `Ledger` with a lock
  - pytest fixtures `client` (session), `table_name` (fresh table per test, deleted afterwards) and `ledger` (parametrized over both implementations; the DynamoDB parameter carries the `db` mark). Test helper `digest_of(ledger: Ledger) -> str`

- [ ] **Step 1: Write the failing journal tests.** Capture of 1000 USD gives `provider_receivable` D 1000 and `merchant_payable` C 1000. Its clean settlement gives `cash_in_transit` D 970, `provider_fees` D 30 and `provider_receivable` C 1000. Together the trial balance is `{cash_in_transit: 970, provider_fees: 30, merchant_payable: -1000, provider_receivable: 0}` in USD. A zero fee or zero net omits that line. `Entry` raises `ValueError` if debits and credits differ in any currency, if there are no lines, or if a line is 0 or less.

- [ ] **Step 2: Write the failing ledger tests.** The contract suite runs these against both implementations:

```python
def test_second_post_is_a_no_op(ledger, cap, stl):
    assert ledger.post(cap) is PostResult.POSTED
    assert ledger.post(stl) is PostResult.POSTED
    before = digest_of(ledger)
    assert ledger.post(stl) is PostResult.ALREADY_POSTED
    assert ledger.post(cap) is PostResult.ALREADY_POSTED
    assert digest_of(ledger) == before and len(ledger.entries()) == 2

def test_eight_racing_posts_write_once(ledger, cap):
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(ledger.post, [cap] * 8))
    assert results.count(PostResult.POSTED) == 1
    assert len(ledger.entries()) == 1
```

Also in the contract suite:
- Same `entry_id` with different lines raises `PostingConflict` and leaves the digest unchanged.
- A settlement with no capture raises `PostingConflict` and writes nothing.
- Status goes absent, `CAPTURED`, `SETTLED`.
- `put_exception` twice stores one exception.

In the DynamoDB integration tests:
- Lost response: a client wrapper performs the first `transact_write_items`, then raises `botocore.exceptions.ReadTimeoutError`. The caller's next `post` returns `ALREADY_POSTED` with one entry.
- A wrapper raising `TransactionCanceledException` with reason `TransactionConflict` twice, then passing through, ends in `POSTED`. If it always raises, `post` re-raises after 8 attempts.
- With 3 MB of entries, `entries()` returns all of them, which proves pagination.

- [ ] **Step 3: Run them.** `docker compose -f infra/local/compose.yaml up -d`, then `uv run pytest -q`. Expected: import errors. If DynamoDB is unreachable, the `client` fixture fails with the message `Start DynamoDB Local: docker compose -f infra/local/compose.yaml up -d`.

- [ ] **Step 4: Implement.** One table with string keys `pk` and `sk`, on-demand billing.

| Item | `pk` | `sk` |
|---|---|---|
| Entry | `ENTRY#<entry_id>` | `ENTRY` |
| Payment | `PAYMENT#<ref>` | `PAYMENT` |
| Exception | `EXC#<exception_id>` | `EXC` |

`post` sends one `TransactWriteItems`: `Put` the entry with `attribute_not_exists(pk)` and `ReturnValuesOnConditionCheckFailure=ALL_OLD`, and `Update` the payment status with its required prior state. On a failed condition, compare the returned entry with the one being posted: equal means `ALREADY_POSTED`, anything else raises `PostingConflict`. On `TransactionConflict`, retry with jittered exponential backoff from 20 ms. Call `hook("before_post")` before the write and `hook("after_post")` after it succeeds. `ledger_digest` is the SHA-256 of canonical JSON of entries, payment statuses and exceptions, each sorted. Set dummy credentials explicitly in `make_client`.

- [ ] **Step 5: Run all checks.** Expected: pass.

- [ ] **Step 6: Commit** `feat: add double-entry ledger with idempotent posting`

---

### Task 5: Facts and window use cases

**Files:**
- Create: `src/settleguard/application/windows.py`, `src/settleguard/adapters/dynamodb/facts.py`
- Modify: `src/settleguard/application/ports.py`, `tests/fakes.py`, `tests/conftest.py`
- Test: `tests/unit/test_windows.py`, `tests/contract/test_facts_contract.py`, `tests/integration/test_windows_dynamodb.py`

**Interfaces:**
- Consumes: Tasks 1 to 4
- Produces:
  - `ports.Fact = PaymentCaptured | SettlementRow`
  - `ports.FactStore(Protocol)`, storage only, no business rules:
    - `add(fact: Fact) -> bool` (True when new; `FactConflict` if the ID exists with other content)
    - `contains(fact: Fact) -> bool`, `remove(fact: Fact) -> None`
    - `counts(window_id: str) -> tuple[int, int]` (captures, rows)
    - `load(window_id: str) -> tuple[list[PaymentCaptured], list[SettlementRow]]`
    - `closed_window(window_id: str) -> WindowClosed | None`
    - `mark_closed(event: WindowClosed) -> None` (repeatable; `FactConflict` if the expected counts differ)
  - `adapters.dynamodb.facts.DynamoFactStore(client, table: str)` and `tests.fakes.InMemoryFactStore()`
  - `windows.record_fact(facts: FactStore, fact: Fact) -> bool` (True when new)
  - `windows.close_window(facts: FactStore, ledger: Ledger, event: WindowClosed, workers: int = 8) -> bool` (False when incomplete)

- [ ] **Step 1: Write the failing contract tests** for `FactStore`, run against both implementations: `add` twice gives True then False; conflicting content raises `FactConflict`; `remove` lowers `counts`; `load` returns everything for its own window only; `mark_closed` twice is fine, and with different counts raises `FactConflict`.

- [ ] **Step 2: Write the failing use case tests** in `test_windows.py`, on the in-memory fakes
  - Closing returns False with one fact missing and posts nothing, then True once it arrives. Repeating it returns True.
  - One fact more than expected raises `WindowOverflow`, and the ledger has no entries.
  - A new fact after close raises `LateFact` and leaves `counts` unchanged. Recording an existing fact after close returns False.
  - Race: a fact store whose `add` closes the window just before writing. `record_fact` raises `LateFact` and the extra fact is gone.
  - `close_window` on `generate(1, 100)` gives exceptions equal to the answer key, one settlement entry per match, and a trial balance summing to zero in each currency. A second call leaves the digest unchanged.
  - A ledger wrapper raises on the third post, then a late fact arrives and is rejected. Calling `close_window` again still completes, with the digest of an uninterrupted run.
  - The same reference captured in windows `w1` and `w2`: closing `w2` raises `PostingConflict`, and the `w1` entries are unchanged.

  `test_windows_dynamodb.py` repeats the answer-key test and the two-window test on DynamoDB, and asserts its digest equals the in-memory digest.

- [ ] **Step 3: Run them.** Expected: import errors.

- [ ] **Step 4: Implement the adapter.** Facts use `pk = FACT#<window_id>#<shard>`, with 16 shards from the SHA-256 of `event_id`, and `sk = CAP#<event_id>` or `ROW#<event_id>`, written with `attribute_not_exists(pk)`. Window state is `pk = WINDOW#<window_id>`, `sk = WINDOW`. Use strongly consistent reads, and paginate.

- [ ] **Step 5: Implement the use cases.**

  Amended during execution: `FactStore.add` returns `ADDED`, `EXISTS` or `WINDOW_CLOSED`, and there is no `remove` or `contains`. Adding a fact is one transaction conditional on its shard's gate item being absent. `mark_closed` writes the window item and all 16 gate items in one transaction. `record_fact` maps the results to True, False and `LateFact`. This replaces an add, re-check and remove sequence that was unsafe with several workers. Facts use the sort key `FACT#<event_id>`, so a capture and a row can never share an ID.

  `close_window` counts facts: below either expected count returns False; above either raises `WindowOverflow`; equal calls `mark_closed`, then counts again and applies the same overflow check. It then loads, matches, posts all capture entries, then all settlement entries, then stores exceptions. Post through a thread pool of `workers`; with `workers=1`, post in order on the calling thread.

- [ ] **Step 6: Run all checks.** Expected: pass.

- [ ] **Step 7: Commit** `feat: add fact storage and window reconciliation`

---

### Task 6: Queue, worker and replay proof

**Files:**
- Create: `src/settleguard/adapters/sqlite/queue.py`, `src/settleguard/application/worker.py`
- Modify: `src/settleguard/application/ports.py`
- Test: `tests/unit/test_sqlite_queue.py`, `tests/unit/test_worker.py`, `tests/proofs/test_replay.py`

**Interfaces:**
- Consumes: Tasks 1 to 5
- Produces:
  - `ports.Message(id: str, body: str, receives: int)`
  - `ports.MessageQueue(Protocol)` with `send(bodies: Iterable[str])`, `receive() -> Message | None`, `ack(id: str)`, `requeue(id: str)` (to the back), `dead_letter(id: str, error: str)`, `pending() -> int`
  - `adapters.sqlite.queue.SqliteQueue(path: Path)`, implementing `MessageQueue`, plus `dead_letters() -> list[tuple[str, str]]` (body, error). Opening a queue makes unacknowledged messages available again.
  - `worker.DrainReport(processed: int, dead_lettered: int, waiting: int)`
  - `worker.drain(queue: MessageQueue, facts: FactStore, ledger: Ledger, workers: int = 8, hook: Callable[[str], None] = no-op) -> DrainReport`

- [ ] **Step 1: Write the failing queue tests** (no `db` marker). Messages arrive in order. An unacknowledged message returns after the queue is reopened, with `receives` increased. An acknowledged one does not. `requeue` moves a message to the back.

- [ ] **Step 2: Write the failing replay tests** (`@pytest.mark.db`), where `run(ledger, events)` drains a fresh queue and returns the digest, using `generate(3, 60)`

```python
def test_ten_shuffles_give_one_ledger(new_ledger, tmp_path):
    digests = set()
    for seed in range(10):
        events = data.events() + random.Random(seed).choices(data.events(), k=30)
        random.Random(seed).shuffle(events)
        digests.add(run(new_ledger(), events))
    assert len(digests) == 1

def test_ten_replays_into_one_ledger_change_nothing(new_ledger, tmp_path):
    ledger = new_ledger()
    digests = {run(ledger, shuffled(data.events(), seed)) for seed in range(10)}
    assert len(digests) == 1
```

  - Both also assert that exceptions equal the answer key and that nothing was dead-lettered.
  - Hypothesis: for up to 8 captures and 8 rows over 3 reference numbers plus a close event, any permutation with duplicated deliveries gives the digest of the sorted order. Run it with `max_examples=300` on the in-memory fakes and `max_examples=25` on DynamoDB, both with `deadline=None`.

  In `test_worker.py`, on the in-memory fakes:
  - A late fact is dead-lettered with `LateFact` and the digest is unchanged.
  - A body that is not valid JSON is dead-lettered and the rest is processed.
  - A close event whose facts never arrive ends with `waiting == 1` and does not loop forever.

- [ ] **Step 3: Run them.** Expected: import errors.

- [ ] **Step 4: Implement.** `drain` calls `record_fact` for facts and `close_window` for close events. An incomplete close is requeued. Stop when the queue is empty, or when every pending message has been requeued with no other progress in between. Dead-letter `ValueError`, `TypeError`, `KeyError`, `FactConflict`, `LateFact`, `WindowOverflow` and `PostingConflict` at once, since retrying cannot help. Let other errors propagate without acknowledging. Call `hook("before_ack")` just before each `ack`.

- [ ] **Step 5: Run all checks.** Expected: pass.

- [ ] **Step 6: Commit** `feat: add worker and prove order-independent replay`

---

### Task 7: Crash proof

**Files:**
- Create: `tests/proofs/crash_worker.py`
- Test: `tests/proofs/test_crash.py`

**Interfaces:**
- Consumes: Tasks 4 to 6
- Produces: `python tests/proofs/crash_worker.py <queue_path> <table> <crash_point> <nth>`, which drains with `workers=1` and sends itself `SIGKILL` on the nth call of that hook. Crash point `none` runs to the end.

- [ ] **Step 1: Write the failing test**

```python
@pytest.mark.db
@pytest.mark.parametrize("point", ["before_post", "after_post", "before_ack"])
@pytest.mark.parametrize("nth", [1, 7, "last"])
def test_kill_then_restart_gives_the_same_ledger(point, nth, ...):
    first = run_worker(queue, table, point, resolve(nth))
    assert first.returncode == -signal.SIGKILL
    second = run_worker(queue, table, "none", 0)
    assert second.returncode == 0
    assert digest_of(ledger) == expected_digest
    assert len(ledger.entries()) == expected_entry_count
```

  Use `generate(5, 30)`. `expected_digest` and the hook counts for `"last"` come from one run without a crash. For `after_post`, also assert between the two runs that the killed worker had written exactly `nth` entries, so the test proves the write survived. Add a case that kills the worker at `after_post` 1, 2 and 3 in successive restarts before letting it finish.

- [ ] **Step 2: Run it.** Expected: fails because `crash_worker.py` is missing.

- [ ] **Step 3: Implement `crash_worker.py`.** Kill with `os.kill(os.getpid(), signal.SIGKILL)`, so no cleanup code runs. Later `after_post` kills count only new posts, because `ALREADY_POSTED` does not call that hook.

- [ ] **Step 4: Prove the test can fail.** Temporarily remove both conditions in `DynamoLedger.post` and make the entry ID random. Confirm the `after_post` cases fail, then restore the code. Record the failure output in the task report.

- [ ] **Step 5: Run all checks.** Expected: pass.

- [ ] **Step 6: Commit** `test: prove a killed worker never double-posts`

---

### Task 8: Benchmark and README

**Files:**
- Create: `src/settleguard/entrypoints/bench.py`, `README.md`, `docs/benchmarks/milestone-1.md`
- Test: `tests/integration/test_bench.py`

**Interfaces:**
- Consumes: Tasks 1 to 5
- Produces: `python -m settleguard.entrypoints.bench [--rows 200000] [--post-rows 20000] [--seed 1] [--json PATH]`, and `bench.run(rows: int, post_rows: int, seed: int) -> BenchReport`

- [ ] **Step 1: Write the failing test** (`@pytest.mark.db`). `run(rows=400, post_rows=100, seed=1)` reports `rows == 400`, `post_rows == 100`, `answer_key_ok is True`, `trial_balance_ok is True`, `double_posts == 0`, and positive seconds for `generate`, `match`, `record` and `post`. `post_rows > rows` raises `ValueError`.

- [ ] **Step 2: Run it.** Expected: import error.

- [ ] **Step 3: Implement.** Generate and match all `rows`, comparing exceptions with the answer key. Then generate a separate dataset of `post_rows` rows, and time recording it and `close_window` on it. Take the median of three matching runs. Use a fresh table and delete it afterwards. Then close a third window of `min(1000, post_rows)` rows twice, giving it a `first_ref` above the others, and report the entries added by the second call as `double_posts`. `trial_balance_ok` means the balance sums to zero in each currency. Print which stages ran on how many rows, the machine, and the line `Local results. Not a measure of AWS throughput.` Exit with status 1 if any check fails.

- [ ] **Step 4: Run all checks, then the default benchmark.** Expected: under about a minute, with every check passing.

- [ ] **Step 5: Run the sign-off benchmark once in the background.** `uv run python -m settleguard.entrypoints.bench --post-rows 200000 --json <scratch path>`. Expected: several minutes. Nothing else may use the CPU heavily while it runs. Write the measured numbers to `docs/benchmarks/milestone-1.md`.

- [ ] **Step 6: Write `README.md`** for a hiring reader: what it does, the three proofs with the command that reruns each, the design in one diagram, the layer map and why adapters can be swapped, why DynamoDB's request token is not enough, measured results with their limits, what is not built yet, and the milestones. Claim nothing that has not been run.

- [ ] **Step 7: Commit** `feat: add 200K-row benchmark and README`
