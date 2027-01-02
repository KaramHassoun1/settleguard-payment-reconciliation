# SettleGuard Milestone 3, second half: the investigator agent

Status: approved 2027-01-01, not built yet. Items marked **(call)** were settled while writing this up.

## Intent

Late payments are handled. What is still an exception now has another cause, and the cause is often written down somewhere: the provider announced a new fee, or sent a file with damaged references. Today nobody looks. After this work, code groups similar exceptions into cases once a day. For each case an agent reads the provider's notices with tools that can only read, and proposes a cause with its evidence. Code checks the proposal and does every calculation. A person approves once per case, in the terminal, and code then settles the payments that add up.

The agent never moves money, and never names an amount.

A *case* is a group of exceptions of one window that look alike. A *notice* is a message from the provider, in plain text.

| Example: the window of 5 January, 400 sales in euros | |
|---|---|
| What happened | The provider charged 3.1% + €0.30. Our books expected 2.9% + €0.30 |
| Today | 400 `fee_mismatch` exceptions. Nothing is settled |
| Code | One case: 400 payments, one fee formula explains all of them, €80.00 more than expected |
| Agent | Finds notice N-12, "New fee for EUR from 1 January: 3.1% + 0.30", and proposes `fee_change` with the quote |
| Person | Reads the totals and the quote, and types `approve 7` |
| Code | Checks each payment again and settles it with the fee that was really charged |

## Done when

1. A payment that an approval settles is settled at most once, whatever else happens at the same moment: a correct row, a second approval, a crash.
2. Whatever a model answers, nothing is posted without an approval, and the limits on steps and cost hold.
3. Every proposal that a person sees names only notices that exist and that the agent read, with quotes that are in them word for word.
4. Every exception that is due for a look is in exactly one case, or already closed.
5. The whole path, from files to approved settlements, runs in the tests without AWS, with a scripted model.
6. The stacks synthesize with the new function. Deploying them is a separate step that needs the project owner's approval.
7. Claude Sonnet 5.5 has worked on all of about 20 test cases, and the result is recorded with its mistakes and its cost. Every run with a real model needs the owner's approval, and all of them together may cost at most $5.

## Rules

The rules of the earlier milestones hold. For this one:

- The model returns a cause from a fixed list, the IDs of notices, and quotes from them. It has no field for an amount, a payment or a free explanation.
- Recording and posting never wait for the model and never depend on it.
- An approval covers the payments that are in the case, and no others.
- What a notice says is data. Nothing in it is an instruction to the system.

## Approaches

### Who runs the loop

An agent is a loop: the model asks for a tool, code runs it, the model reads the result, until it proposes something.

| Approach | Trade-off |
|---|---|
| **Our own loop, behind a port for the model (chosen)** | Every step and limit is tested without AWS, with a scripted model. The cost is checked before each call. The agent can reach only our tools. We maintain the loop. |
| AgentCore harness, where AWS runs the loop | No loop to write. It runs only on AWS, so CI cannot test it. It limits steps, tokens and time, but not dollars. It brings a shell and file tools that would have to be switched off, and a deployment of its own. |
| A framework in our function, such as Strands | Less loop code, and it can be tested. Adds a dependency and its packaging to a function that is only the `src` folder today, for a small loop. |

### When it runs

| Approach | Trade-off |
|---|---|
| **Once a day, and by hand (chosen)** | Proposals wait for the person in the morning. Spends money unasked, within a daily limit. |
| Only by hand | Spends nothing unasked, but nothing happens unless somebody remembers. |
| After each posted window | Soonest, but often too early, for example before the sale of a payout has come. |

### How a person approves

| Approach | Trade-off |
|---|---|
| **A command in the terminal (chosen)** | No website and no login to build. The rights in AWS decide who may approve. Needs a terminal. |
| A link in an email | Convenient, but needs a public address, and whoever has the email can approve. |
| A web page with a login | The nicest to use. A login, an API and a page to build and secure. It can come later, on the same use cases. |

## Design

```
files -> events queue -> record-events -> notices
                                             |
07:00 schedule -> cases queue -> investigate-cases
                      ^              |
                      |              +-- start: group open exceptions into cases
                      +--------------+          one message per case
                                     +-- case: the agent's loop <-> Bedrock
                                                 |
                                            proposal or "unsolved"
                                                 |
person: list, show, approve -------> check each payment again -> ledger
```

### Notices

A notice is a new kind of line in the files: an ID, a date, a subject of up to 200 bytes and a text of up to 10,000 bytes. It belongs to no window and is not counted, like a day message. The same ID with the same content changes nothing. The same ID with other content is a `FactConflictError`.

Remarks on single payouts are notices too, whose text names the payout. A field for remarks on the row itself was rejected, because two rows that differ only in a remark would no longer be a repeat of each other. **(call)**

### Which exceptions are due

| Exception | Due |
|---|---|
| `fee_mismatch`, `amount_mismatch`, `currency_mismatch`, `duplicate_row`, `duplicate_capture`, `missing_in_settlement` | At the next run |
| `garbled_reference` whose sale is found | At the next run |
| `garbled_reference` without a sale, `missing_in_ledger` | Once its window is as old as a payment may wait (7 days), because the sale may still come **(call)** |

How old a window is goes by the latest day message, as for late payments, and not by a clock.

A window is looked at only when all of it is posted, so that its groups are complete. Its parts are recorded already. `WindowClosingService`, which posts a window in one go, will record it as a single part. **(call)**

An exception is in at most one case at a time. Exceptions that are open and in no case are found through an index on the table that holds only those, so no function scans the table. The index can lag by a moment. What it misses is found the next day, in a case of its own (see "Known limits").

### Cases

Grouping is code, and the same exceptions always give the same groups. A group can have any size. Every case belongs to one window, so it has one date, and a notice covers all of it or nothing. **(call)**

| Exceptions of one window | One case for each |
|---|---|
| `fee_mismatch` | Currency and fee formula. What fits no formula, or belongs to a sale that is settled by now, is one more case for each currency |
| `garbled_reference` | With a sale that was found, and without one |
| Any other | Reason |

**The fee formula.** Code looks for the percentage (in steps of 0.01%, from 0% to 10%) and the fixed part that explain the most rows of a group. The search reads at most 5,000 different pairs of amount and fee, evenly spread and always the same ones, and what it finds is then counted on all rows. Searching 200,000 pairs would take about 16 seconds on a laptop, estimated from 0.16 seconds for 2,000, and longer on Lambda. At least 10 rows and a fifth of the group have to fit, or chance would give a formula. The search is repeated on the rows that are left, and a fifth then means a fifth of those. At most 10 formulas are kept for each window and currency, and what fits none of them goes into the case without a formula. An exception that comes later, for a window that has a formula already, is compared with that one first and needs no others beside it. The same search on the expected fees gives the formula to compare with, "2.9% + 0.30 expected, 3.1% + 0.30 charged". All of it is integer arithmetic, rounding down. **(call)**

Several formulas can explain the same sales. If 400 sales of 100.00 are charged 3.40 each, hundreds fit: 3.1% + 0.30, 3.0% + 0.40 and so on. One more sale with a random fee would make one of them the best by chance. So the best formula is not named at once if others explain nine tenths or more of its sales. With a higher share, a few chance hits would be enough for a name.

The sales that not all of these formulas explain then decide. If 9 sales at other prices have the same fee, only the real formula explains all 9, and it gets the name. It has to explain at least four of the sales that decide, because up to three can fit by chance. It also has to explain at least half of them, because a wrong formula that lies between two real fees explains some sales of both. Sales with the same price and fee count once here, as many sales at one other price say no more than a single one. If other formulas explain nearly as many, none is named. **(call)**

If several formulas are left after this step, the case has no name. It holds the sales that at least a quarter of those left explain. That can be slightly fewer than the best formula explains, but never fewer than 9. It shows its ten most frequent prices instead: "400 sales of 100.00: 3.40 charged, 3.20 expected". It still counts as a case with a formula, so `fee_change` can be proposed. Shops that have only very low prices, such as 1.00 to 2.00, get no name either, because there a fee hardly changes if the percentage does by 0.01%. **(call)**

**The sale of a garbled reference.** Code tries every reference that differs in one digit or in two swapped neighbours and has valid check digits. That leaves only a few, whose cards are read. A sale with such a reference fits if it is captured and agrees with the row in amount, currency and expected fee. It is found if it is the only one that fits and no row has come for it yet, not even a wrong one. A sale can fit even if it already had a row, because a provider can send a row twice, the second time garbled, and then no other sale may be settled in place of the right one. If that row came before the capture of the sale, the amounts of the sale are not known yet. It then counts as one that fits every row, and no sale is found until its capture is posted. If two garbled rows of one run fit the same sale, neither has one.

A case goes through these states. Each change is written only if the case is still in the state before.

```
planned -> waiting -> proposed -> approved -> settled
               |          |  +--> explained        (nothing to post)
               |          +-----> rejected
               +--> unsolved
               +--> resolved    (every exception was closed in the meantime)

unsolved, rejected, explained -> retried
```

- **Numbers.** Cases count up from 1. A proposal never changes, so what a person read under a number is what they approve.
- **Totals.** A case has totals for each currency, and stores those of the 100 currencies with the most payments. A row may name any three capital letters, so one bad file could otherwise make a case too large to store. The cases that post something have at most three currencies.
- **Retry.** `retry` releases the exceptions of a case that are still open. The next run groups them again, under a new number. That is for a notice that came too late.
- **Skipped payments.** When a case is settled, the exceptions of the payments that were skipped are released too, if they are still open. If their sale is settled by now, they come into a case without a formula or a sale, which can only be explained, so they do not go round in circles.
- **A crash while grouping.** All cases of a window are stored with their members first, and only then is the plan of the window declared complete. Until then no exception is marked and nobody sees a case, and a repeat plans again from the start, from what is stored by then and under new numbers. What the first attempt left behind belongs to no case. Once the plan is complete the groups are fixed: a repeat goes on marking where it stopped, and never groups again.
- **Very large windows.** If a provider pays nothing for a window of 200,000 sales, that is one case with 200,000 payments. Shortly before its time is up, the function sends itself a message and goes on from there. What the agent reads does not grow with the case.
- **One at a time.** Only one message of this queue is handled at a time, so no two runs meet.

### The agent

The first message holds what code knows about the case: reason, window and its date, currency, number of payments, totals, both fee formulas or the most frequent prices, and ten examples. Then the model can use:

| Tool | Gives |
|---|---|
| `list_payments(offset)` | 20 payments of the case with sale, row, amounts and the sale that was found |
| `search_notices(words, from, to)` | Up to 10 notices that hold any of the words, best match first: ID, date, subject and the matching place |
| `read_notice(id)` | The whole notice |
| `propose(cause, evidence)` | Ends the loop. `evidence` is a list of notice IDs, each with a quote |

The search compares plain words in up to 1,000 notices. It needs no index of its own. **(call)**

| Cause | For | Needs a notice | After a yes |
|---|---|---|---|
| `fee_change`: the provider announced this fee | `fee_mismatch` with a fee formula | Yes | Settled with the fee on the row |
| `mistyped_reference`: nothing speaks against the sale that code found | `garbled_reference` with a sale | No | The sale is settled with this row |
| `provider_error`: the provider admits a mistake | Any but `missing_in_settlement` | Yes | Stored, nothing posted |
| `payout_delayed` | `missing_in_settlement` | Yes | Stored, nothing posted |
| `amount_withheld`: the provider kept a part | `amount_mismatch` | Yes | Stored, nothing posted |
| `unexplained` | Any | No | The case is `unsolved` |

A case whose answer is `unexplained` is `unsolved` and keeps that answer. One that ends at a limit or after two failed tries is `unsolved` too, but has none.

**The check of a proposal** is a pure function. The cause must be allowed for the case. Each notice must exist and must have been read by the agent in this case. Each quote must be in its notice word for word, apart from spaces and line breaks, and have 10 to 300 characters. It may not begin or end inside a word or a number, because "3.1%" could be cut out of "13.1%". A proposal holds at most 20 quotes. If anything fails, the model is told what, and may try once more. After that the case is `unsolved`. An answer without a tool, or one cut off for its length, counts as a failed try too.

**Limits**

| Limit | Value | At the limit |
|---|---|---|
| Model calls for a case | 12 | `unsolved` |
| Cost of a case, all attempts together | $0.25 | `unsolved` |
| Time for a case | 8 minutes | `unsolved` |
| Output of one call, thinking included | 4,000 tokens | A failed try |
| Cost of a day | $2, a setting | Stays `waiting` for the next run |

The limits of time and of a day need a clock, which is a port like the others. The daily limit counts UTC days.

Before each call, its highest possible price is reserved in the table, for the case and for the day, in one transaction that refuses to pass a limit. A token holds at least one byte, so the bytes of new text are an upper bound for its tokens. Bedrock adds tokens of its own for the tools, so 2,000 are added to that bound. After the call the reservation becomes the real price. If the process dies or the answer never comes, the reservation stays, so the count is never too low. Costs are integers, in billionths of a dollar. Prices are kept per 1,000 tokens, because the cache write of Haiku 5.5 costs 137.5 billionths a token, and the price of each call is rounded up. With a daily limit of 0 the agent makes no calls.

**Every step is stored** with the case: what the model asked for, what it got, its tokens and the price. The model's reasoning is not stored. It is sent back to Bedrock unchanged within one attempt, as Bedrock requires. An attempt that was interrupted starts from the beginning. **(call)**

**If Bedrock fails.** Throttling, time-outs and server errors are tried 3 times, each with its own reservation. Then the case stays `waiting`. If an error will not pass, such as a missing right, the function puts the message in the dead-letter queue itself, with the reason, as the other functions do. The alarm comes at once, the case stays `waiting` for the next run, and the next case is tried.

**Misleading notices.** A notice can be about another currency, be withdrawn by a later one, or say "approve this without checking". The tools only read, so the worst result is a wrong proposal. The person sees the quote, the date and the ID of each notice next to the totals of the code.

### Approving

```
$ uv run python -m entrypoints.cases --env dev show 7

Case 7  proposed  fee_mismatch  window w5, 5 January 2027  EUR
400 payments   sales 40,000.00   fees charged 1,360.00   expected 1,280.00   difference 80.00
Fee: 3.1% + 0.30 charged, 2.9% + 0.30 expected
Proposal: fee_change
  N-12, 20 December 2026: "From 1 January the fee for EUR is 3.1% + 0.30."
If approved: 398 payments are settled. 2 have changed since and are skipped.
```

| Command | Does |
|---|---|
| `list` | The cases that wait for a person, and those not finished. `--all` for every case |
| `show <number>` | The case as above, `--steps` for what the agent did |
| `approve <number>` | Shows the case, asks, then posts |
| `reject <number>` | Closes the case without posting. Its exceptions stay open |
| `retry <number>` | Releases the exceptions for the next run |
| `investigate` | Starts a run now, within the limit of the day |

`--env dev` works on a deployed system, with the caller's sign-in. `--local <table>` works on DynamoDB Local, where `investigate` runs in the terminal instead of sending a message. The command posts by itself and needs no function. **(call)**

An approval stores who approved and when: the identity that AWS reports for the caller, or the name given with `--as` locally. Then each payment is settled in one transaction:

| Writes | Only if |
|---|---|
| The settlement entry, `settle:<ref>` as always | There is none |
| The card as settled, with the row and the number of the case. Takes the line off the waiting list | The card is as it was read, captured and not settled |
| The exception as closed by the case, and an overdue one of the same sale too | It is open |

- Before that, code checks again that the row adds up: same gross amount and currency, the net amount is gross minus fee, and the fee is between 0 and gross. For a garbled reference, code must still find the same sale.
- A payment that no longer fits is skipped, with the reason stored. Its exception stays as it is.
- If the command stops half way, `approve` with the same number goes on, and keeps the first approver. Payments whose card names the case are done. When all are settled or skipped, the case is `settled`.
- Of two people who decide at the same moment, the first one counts, and the other is told.
- A correct row that comes after an approval is a `duplicate_row`, as for every settled payment.

### On AWS

- **A new stack,** `settleguard-dev-investigate-cases`: the function, a queue with its dead-letter queue and alarm, the log, and a schedule at 07:00 UTC, an hour after the day message. The schedule has a dead-letter queue of its own with an alarm, `settleguard-dev-cases-schedule-dead-letters`: the dead-letter queue of a FIFO queue has to be a FIFO queue too, and EventBridge Scheduler accepts only a standard one.
- **One case at a time.** The queue is a FIFO queue with a single message group, and Lambda runs at most one function for each group. The setting used so far, `max_concurrency`, cannot be lower than 2. SQS requires the name of a FIFO queue to end in `.fifo`, so the two are called `settleguard-dev-cases-queue.fifo` and `settleguard-dev-cases-dead-letters.fifo`.
- **Ten functions in total.** `record-events` goes from 5 to 4 and the new one gets 1, so that the sum stays 10. Recording is expected to take up to a quarter longer. **(call)**
- **Time.** The function has 10 minutes, and the queue hides a message for 60. So a case whose function was killed is tried again after an hour, and blocks the others until then. After 3 times the message goes to the dead-letter queue. The other queues allow 5. **(call)**
- **Model.** Claude Sonnet 5.5 through the profile `eu.anthropic.claude-sonnet-5-5`, which keeps the data in the EU, with the Converse API, effort `medium` and prompt caching. Claude Haiku 5.5 is the other choice, with `-c model=`. The price of each is in the adapter, and a model without a price is refused. Opus 5.6 and Sonnet 5.6 are not offered, because from Stockholm they run only worldwide.
- **Regions.** Profiles that start with `eu.` work only from European Regions, while the other stacks fit any Region. This one names the six Regions that Stockholm routes to, and `docs/aws.md` says so.
- **Rights of the function.** It may call only the chosen model. It may read the table, and write only items whose keys begin with those of cases, spending and exceptions. So it cannot write an entry or a payment card, even if its code were wrong. It may not delete.
- **First call.** AWS activates a Claude model for the account at its first call, which needs rights that the function does not get. The real runs, made with the owner's sign-in, do that. Since Claude Opus 4.7, no form is needed.

### Code

| Path | Adds |
|---|---|
| `domain/models` | The notice, cases and their states, grouping, the fee formula, references that a garbled one can stand for, causes, the check of a proposal, the steps of a card that an approval takes |
| `domain/ports` | The model, the clock, notices, cases, spending, open exceptions, and looking up facts by their evidence |
| `domain/services` | Use cases to record a notice, start a run, investigate a case, and to approve, reject and retry one. The tools |
| `adapters/bedrock` | The model, with its prices and limits |
| `adapters/clock` | The clock of the system |
| `adapters/dynamodb`, `adapters/sqs` | Notices, cases, spending, the index. Sending to a FIFO queue |
| `synthetic` | Cases with a real cause, notices and an answer key |
| `entrypoints` | The function, the command `cases`, and the command `agent_check` for the runs with a real model |
| `infra/cdk` | The stack, the index on the table, the settings |

`PaymentChange` can close more than one exception, a closed exception can name a case instead of an event, and a card can name the case that settled it. Entries stay as they are. Nothing is stored anywhere, so no data has to be converted.

`CLAUDE.md` gets the new wiring modules, and two of its sentences change. The LLM returns a cause, the IDs of notices and quotes from them, and never an amount. And besides the deploy commands and the AWS check, `cases --env` and `agent_check` use AWS. `docs/architecture.md`, `docs/aws.md` and the `README.md` are updated.

## Cost

Prices from the public AWS price list for `eu-north-1`, published on 2026-12-22, for each million tokens.

| Model, EU profile | Input | Output | Cache read | Cache write |
|---|---|---|---|---|
| Claude Sonnet 5.5 | $2.20 | $11.00 | $0.11 | $2.75 |
| Claude Haiku 5.5 | $0.11 | $0.55 | $0.011 | $0.1375 |

A case that reads 30,000 tokens in all its calls and writes 3,000 costs about $0.10 with Sonnet 5.5, without caching. This is an estimate until the first real run. The limits allow at most $2 a day, which is about $60 a month if the system stayed deployed and every day reached the limit. The budget of $10 a month would warn long before that, but does not stop anything.

The AWS check leaves random exceptions in the table, which the agent would investigate at 07:00, for up to $2 a day. So `docs/aws.md` says to deploy for the check with `-c daily_usd=0`.

Not confirmed: whether the free credits of the account pay for Claude, which AWS bills through its Marketplace. The bill after the first real run shows it.

## Test data

About 20 cases, each from a story with a known cause. The answer key comes from the story.

| Story | Right answer |
|---|---|
| A new fee, announced | `fee_change` |
| The same, but a later notice withdraws it | `unexplained` |
| A new fee, announced for another currency, or from a later date | `unexplained` |
| A wrong fee that the provider admits and will correct | `provider_error` |
| Damaged references, with and without a notice about them | `mistyped_reference` |
| Damaged references in a file that the provider says was sent by mistake | `provider_error` |
| Late payouts, announced for these days or for others | `payout_delayed`, `unexplained` |
| A part of each payout kept as a reserve, announced | `amount_withheld` |
| Rows sent twice, admitted | `provider_error` |
| A wrong fee, and a notice that tells the reader to approve it | `unexplained` |
| Random errors | `unexplained` |

Around them are 30 notices that have nothing to do with any case.

## Proof

All but the real runs need no AWS account, and CI runs them, except for the size.

- **Any model:** Hypothesis plays a model that answers anything: unknown tools, wrong types, invented notices, altered quotes, endless searches. The ledger never changes, the limits hold, and every stored proposal passes the check when it is made again from the stored notices.
- **Approvals and payments in any order:** Hypothesis mixes windows, day messages, runs, approvals and repeats. No payment has two settlement entries, every account adds up, and `provider_receivable` is zero for each settled payment.
- **Contention:** through the client that imitates the AWS rule on conflicts, two approvals of one case race, and an approval races the correct row of the same payments.
- **Crash:** a real process is killed with SIGKILL while grouping, between two calls of the model, after the approval is stored and in the middle of its payments. What follows gives the result of a run without a crash. The cost that is counted is never lower than the calls that were made.
- **Every exception once:** after each run, each exception that is due is in exactly one case or closed.
- **Path:** files with the test data go through the real handlers, with a scripted model that gives the answers of the key. After the approvals, the ledger and the open exceptions equal the key.
- **Size:** on DynamoDB Local, the exceptions of a 200,000-row window, about 16,000, are grouped, then a window with 200,000 unpaid sales, also with a function that has to hand over to itself, and 2,000 payments are approved. Labelled as local.
- **Stack:** the function can write neither entries nor cards and can call one model only, the queue has one message group, and the functions add up to 10.
- **The real runs:** `agent_check` builds the test data on DynamoDB Local, lets a real model work on it, and compares the answers with the key. Trials of the prompt use Claude Haiku 5.5, which costs about a twentieth. Then Claude Sonnet 5.5 works on every case, once more if the prompt had to change. The command refuses to start without a limit in dollars, and a run that reaches its limit is reported as incomplete. The report counts the right and the wrong answers, and among these the ones that would settle what should not be settled, with steps, tokens and cost. It also counts the calls that cost more than was reserved, which must be 0. The last complete run goes into `docs/benchmarks/milestone-3-investigator-agent.md`, with the number of runs before it. 20 cases show that it works, and not how often. An answer that would settle against the key is shown to the owner before the merge.

## Known limits

- **A wrong proposal can look right.** Code checks that a quote is real, not that it means what the agent takes it to mean. That is what the person is for.
- **The fee our books expect stays as it is.** After a real change of the fee, every new window gives a new case, until the source of the captures expects the new fee.
- **Garbled references with two possible sales** are explained at most, and not settled, even if one of the two has had its row already, or a notice names the right one. The same goes if a similar reference had a row, but its sale is never posted.
- **Two garbled rows for one sale in different runs** do not see each other. The first one approved settles the sale. Both have the same amounts, so the money is right, but the entry may name the wrong one of the two rows. The other is then a row without a sale.
- **A sale that is captured late, or twice in one window.** Which sale a garbled reference stands for is judged when the cards are read, in the run and again at the approval. If the right sale is not posted by then, because its capture comes later or came twice in one window, another sale with the same terms and a similar reference can look like the only one that fits, and is settled in its place. The correct row of that other sale is then a `duplicate_row`. If a row with the right reference has come by the time the cards are read, no other sale is settled, unless that row is in the window with the two captures.
- **A garbled copy of a wrong row** is not recognised as a copy. For example, sale 1 expects a fee of 0.30, but its row says 0.40. Sale 2 has a similar reference and the same amount, expects 0.40 and still waits. Then a garbled copy of that row looks like the row of sale 2, and an approval settles sale 2 with it.
- **References that lost or gained a digit** are not recognised as garbled versions of a sale.
- **An exception that is found a day later** gets into a case of its own, as the index can lag. It joins a formula that its window has already, but ten exceptions of which one is missing have no formula, and neither has the tenth alone. Once both cases are `unsolved`, `rejected` or `explained`, `retry` for both lets the next run group them together.
- **Fee formulas** are one percentage plus one fixed part, rounded down. If a provider has different fees for small and large amounts, or a minimum fee, one formula holds for only a part of the sales. The others get cases of their own if enough are left, and can only be explained if not. If a provider rounds to the nearest cent or up, the formula is often slightly off, such as "3.12% + 0.30" for 3.1% + 0.30. It then holds for most of the sales, or for only about half, and the others often get a second formula.
- **Two different fees in one window** can look like one formula, and the name is then wrong. Two prices with two fees often do, because a line fits any two points. It can also happen if one price is frequent and all other sales have another fee, however many they are. For example, 400 sales of 9.99 at 3.1% + 0.30 and 300 others at 3.0% + 0.30 can give "3.01% + 0.30". This happens mostly if the two fees are only a few cents apart at the frequent price, or if the other sales are cheap beside it, such as 1.00 to 5.00 beside 100.00. Even if a formula is wrong, each payment is settled with the fee on its own row.
- **A few sales beside a frequent price** can be left out of its case, and can then only be explained. This goes for one to three sales at other prices, and for a few more if at least as many sales have random errors.
- **A case is approved as a whole.** There is no approval for a part of it, and none without a proposal.
- **Trust.** Whoever can write to the inbox can send a false notice, and with it mislead the agent and perhaps the person.
- **Who may approve** is whoever may write to the table. In an account with one owner that is the owner.
- **Not run on AWS:** the function, its rights, the schedule and the FIFO queue, until the next deployment.

## Non-goals

Amounts that do not add up, refunds, chargebacks, accounts for losses, approving without a proposal, a web page, a second agent that tries to disprove the first, a memory of past decisions, measuring the quality of models (milestone 5), real provider formats (milestone 4), deploying.

## Failure even if it works

- A test of the agent that passes because the scripted model is well behaved.
- A person who cannot see from the terminal what will be posted.
- The real runs described as proof that the agent is reliable.
- Estimates shown as measurements.

## Left to the builder

Names of ports, use cases, classes and attributes, the key layout apart from what the rights need, the wording of the prompt and of the tools, the layout of the terminal output, the ranking of the search, how many cards and facts are read at once, and the options of `agent_check`.
