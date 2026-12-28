# SettleGuard Milestone 1: local core

Status: approach and design approved 2026-12-27. Items marked **(call)** were settled while writing this up.

## Intent

SettleGuard reconciles payment provider settlement files against a double-entry ledger and resolves exceptions safely. It is a portfolio project: senior backend and AI hiring teams should be able to see, and rerun, proof that it never double-posts.

Milestone 1 proves the core on one machine, with no AWS account and no LLM.

## Done when

1. Replaying the same events 10 times, in any order, gives the same ledger.
2. A process crash after the write never double-posts.
3. A benchmark runs on 200K settlement rows.

## Rules for every milestone

- Money is integer minor units, never floats. Debits always equal credits.
- Posting is idempotent through a DynamoDB conditional transaction.
- The LLM returns a reason code and evidence IDs, never an amount.
- No NAT Gateway, no always-on compute.

## Approaches

| Approach | Trade-off |
|---|---|
| **Record first, match when the window closes (chosen)** | Result depends only on the set of events. Nothing posts until the window is complete. |
| Match on arrival, reverse mistakes | Posts sooner, but the journal depends on arrival order, which fails proof 1. |
| Full event sourcing with rebuilt balances | Also correct, but adds machinery this proof does not need. |

## Design

```
generator -> queue -> worker -> record fact
   |                    |
   |                    +-- on window close, once every fact has arrived:
   |                          matcher (pure) -> post entries / store exceptions
   +-> answer key (tests and benchmark only)
```

### Events

- `PaymentCaptured`: our own books. Payment reference, amount, currency, expected fee.
- `SettlementRow`: the provider's claim. Payment reference, gross, fee, net, currency.
- `WindowClosed`: the expected number of captures and rows in the window.

Every event has a permanent `event_id`. The same ID with the same content is a redelivery and changes nothing. The same ID with different content is an error.

Events have size limits, so that every accepted event can be stored in DynamoDB. A message that breaks one is dead-lettered and never blocks the queue:

- Amounts: at most 10^15 minor units in magnitude.
- `event_id` and `window_id`: at most 128 bytes of UTF-8.
- A row's payment reference: at most 256 bytes of UTF-8.
- All text must be valid UTF-8.

Payment references look like `PAY-0000000042-NN`, where `NN` is a mod-97 check. That lets the matcher tell a garbled reference from an unknown payment without guessing. **(call)**

### Window completion

- A close event that arrives early goes back on the queue until the recorded counts reach the expected counts.
- More facts than expected stops the window with an error. Nothing is posted.
- A new fact for an already closed window is rejected to the dead-letter list, never silently dropped. It is not stored, so it cannot stop a half-posted window from finishing after a crash.
- Closing is atomic. Adding a fact and closing the window are conditional transactions on the same gate items, so once a window closes its set of facts is frozen.
- Completion relies on counts. If the declared counts are too low, whichever fact arrives after the count is reached is the one rejected. It goes to the dead-letter list, so the bad declaration is visible.
- Each window is self-contained. A payment captured in one window and settled in another appears as an exception in both. Carrying these over belongs to milestone 3. **(call)**

### Matching

A pure function over a window's captures and rows. Checks run in this order:

1. Bad check digits: `garbled_reference`.
2. No capture for the reference: `missing_in_ledger`.
3. Several captures share a reference: `duplicate_capture`, and none of them post. The generator never produces this; it guards against bad upstream data. **(call)**
4. Several rows share a reference. If they are identical, the lowest event ID is kept and each extra is a `duplicate_row`. If they differ, the whole group is one `duplicate_row` and no settlement posts.
5. `currency_mismatch`, then `amount_mismatch` (gross differs, or net is not gross minus fee), then `fee_mismatch`.
6. Captures with no row: `missing_in_settlement`.

A garbled row therefore produces two exceptions: the row, and the capture left without a row.

### Ledger

Accounts: `provider_receivable`, `merchant_payable`, `cash_in_transit`, `provider_fees`.

| Entry | Debit | Credit |
|---|---|---|
| Capture | `provider_receivable` gross | `merchant_payable` gross |
| Settlement | `cash_in_transit` net, `provider_fees` fee | `provider_receivable` gross |

- Capture entries post at close for every capture with a unique reference, since they come from our own books. Only clean matches get a settlement entry. Exceptions post nothing. **(call)**
- An entry is one DynamoDB item holding all its lines. Unbalanced entries cannot be constructed.
- Entry IDs are `capture:<payment_ref>` and `settle:<payment_ref>`, so a payment can be settled once, ever.
- One transaction writes the entry (only if absent) and moves the payment: absent to `CAPTURED`, or `CAPTURED` to `SETTLED`.
- If the entry already exists and is identical, that is success. If it differs, posting stops with an error.
- Transaction conflicts are retried with backoff. DynamoDB Local never raises them, so tests inject them.
- DynamoDB's own request token lasts 10 minutes and is not relied on.
- Balances are calculated from the journal. A stored running total would be a hot item.
- Entries carry no wall-clock time, so ledgers can be compared by hash. **(call)**

### Local queue

A SQLite file with at-least-once delivery, retries and a dead-letter list. It must outlive the worker process for the crash proof to mean anything. SQS replaces it in milestone 2. **(call)**

### Code architecture

Clean architecture, requested by the project owner on 2026-12-27. Dependencies point inwards only, and an automated import check fails the checks when they do not.

| Layer | Holds | May depend on |
|---|---|---|
| `src/settleguard/domain` | Events, matcher, journal rules, errors | Standard library |
| `src/settleguard/application` | Use cases, and ports for the ledger, fact store and queue | `domain` |
| `src/settleguard/adapters` | DynamoDB and SQLite implementations of the ports | `application`, `domain` |
| `src/settleguard/synthetic` | Data generator | `domain` |
| `src/settleguard/entrypoints` | Commands now, Lambda handlers later | All of the above |

`infra/` holds deployment only: `infra/local` now, `infra/cdk` in milestone 2. Business rules such as late events and window overflow live in `application`, not in the DynamoDB code. One contract test suite runs against every implementation of a port, including the in-memory ones used for fast tests. **(call)**

## Proof

- **Replay:** 10 shuffles, with duplicated deliveries, into 10 empty ledgers give one hash. 10 replays into one ledger leave its hash unchanged. Hypothesis searches for a counterexample.
- **Crash:** a real worker process is killed with SIGKILL before the write, after the write, and before acknowledgement. After a restart the ledger hash equals that of a run without a crash.
- **Benchmark:** matching runs on all 200K rows and is checked against the answer key. Recording and posting are timed separately. DynamoDB Local manages about 1,600 posting transactions a second on this Mac, so posting uses a 20K-row sample by default and all 200K rows for sign-off. Results are labelled local and are not a claim about AWS throughput.

## Non-goals

AWS, CDK, an LLM, real provider formats, refunds, chargebacks, currency conversion, a user interface.

## Failure even if it works

- A test that only simulates a crash with an exception.
- Benchmark numbers that hide which stages were sampled.
- Answer-key data reaching the matcher.

## Later milestones, each with its own design

2. AWS ingestion and posting with CDK. Posting work is split across messages to fit Lambda's time limit.
3. Durable exception flow: Bedrock, policy check, human approval, posting.
4. LLM evaluation, failure drills, dashboards, portfolio write-up.

## Left to the builder

Internal helpers, error message wording, test data builders, and the layout of private functions.
