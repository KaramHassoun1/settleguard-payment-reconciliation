# SettleGuard Milestone 3, first half: late payments

Status: approved 2026-12-31, built, not yet run on AWS. Items marked **(call)** were settled while writing this up.

## Intent

A provider often pays days after the sale. Today that gives two exceptions, one in the window of the sale and one in the window of the payout, and the payment is never settled. After this work a payment waits for its payout, and is settled whichever window brings it. What is still an exception then deserves a look, by a person or by the agent of the second half of this milestone. Late payments do not depend on that agent.

A *capture* is a sale in our own books. A *row* is the provider's payout for it.

| A sale of €100 on 1 January, paid on 3 January | 1 January | 3 January |
|---|---|---|
| Today | `missing_in_settlement` | `missing_in_ledger`, never settled |
| After this work | Posted, waits | Settled, no exception |

## Done when

1. Several windows, processed in any order, interleaved, repeated and mixed with day messages, give the [same result](#the-same-result).
2. No payment is settled twice, also when two windows that pay it are posted at the same moment.
3. A crash at any new step, followed by a redelivery, gives the result of a run without a crash.
4. Every posted payment is accounted for: settled, waiting, overdue with an open exception, or with an open exception for the rows that came.
5. 200,000 payments captured in one window and paid in the next are posted on DynamoDB Local, and agree with an answer key.
6. The stacks synthesize with the daily schedule. Deploying them is a separate step that needs the project owner's approval.

## Rules

The rules of milestones 1 and 2 hold. For this milestone:

| What arrives | What happens |
|---|---|
| A capture without a row | Posted as today. It waits, and is not an exception |
| A correct row in a later window | Settles the payment, and closes its exception if there is one |
| Nothing for 7 days (a setting) | `missing_in_settlement`. A row after that still settles the payment and closes the exception |
| A row without a capture | `missing_in_ledger` at once. If the capture arrives later, the exception is closed and the row counts as if it had come after the capture |
| A row with a wrong amount, fee or currency | An exception for the row. The payment is not settled, but it no longer waits, so there is one exception and not two |
| First a wrong row, then a correct one in a later window | The correct one settles the payment. The exception for the wrong one stays open |
| Two correct rows, in different windows | The first one processed settles the payment, the other is a `duplicate_row` |
| A second capture with the same reference, in another window | The first one processed counts, the other is a `duplicate_capture`, and the rest of the window is posted. Until now it stopped the window |

The rules inside one window stay as they are. If the rows of one window for one payment differ from each other, they are one `duplicate_row` and none of them settles it. That holds for a payment captured in another window too, where such a group counts as a wrong row. **(call)**

7 days are calendar days, counted from the date of the window. A payment of 1 January is flagged by the message for 8 January. **(call)**

### The same result

The result is every journal entry, the status of every payment and every open exception. A closed exception is history: it says that a payment was flagged, and what ended that. Whether there is one depends on what had arrived by then, so it is not compared.

A posted entry is never changed. That leaves two cases in which the order can be seen, and the tests name both:

- **Two correct rows in different windows.** Which one is named in the entry and which in the exception depends on the order. Amounts, statuses and the number of exceptions do not.
- **Two captures with one reference in different windows.** The first one processed is in the ledger. If their amounts differ, the money depends on the order. This is an error in our own books, and undoing it would take reversing entries, which are out of scope.

## Approaches

| Approach | Trade-off |
|---|---|
| **One card per payment (chosen)** | Each payment is decided in one place, and two windows that touch it meet at one item. Changes the posting code that is already proven, and costs two more writes for each payment that waits. |
| A second step for leftovers | Posting a window hardly changes. Adds a function, a queue and an alarm, late payments settle only after the second step, and two places decide about one payment. |
| Match the windows of the last days again at each close | No new state, but it reads every window several times and misses a row that comes after those days. |
| Carry leftovers into the next window | Common in bookkeeping, but it needs the windows in order. |

### Where the date comes from

| Approach | Trade-off |
|---|---|
| **A daily message in the events queue (chosen)** | Flags a payment even if the provider sends nothing. The date is an event like any other, so nothing in `domain` or `application` reads a clock, and replays include it. |
| The dates of the windows | Nothing new to run, but a silent provider is never noticed. |

## Design

```
files ---------------+
                     v
daily schedule -> events queue -> record-events -> facts
                                       |
                                       +-- window complete: one message per part ------+
                                       +-- day message: one per section of the list ---+
                                                                                       |
                                                                                       v
ledger, payment cards, waiting list, exceptions <- post-parts <-------------- parts queue
```

### Events

- `WindowClosed` gains the date of its window. Closing a window again with another date is a `FactConflict`, like other counts.
- `DayStarted` is new and holds a date. EventBridge Scheduler can only insert a full UTC time, such as `2027-01-08T06:00:00Z`, so the codec takes the date from that. It is not a fact: it belongs to no window and is not counted.

### Evidence names the window

An event ID is unique only within its window. So far the evidence of an entry always came from one window, so the ID was enough. Now a capture and its row can come from two. If a provider numbers its rows from 1 in every file, the rows `1` of two windows would give the same settlement entry, and the second payout would pass for a repeat. Evidence therefore names an event by its window and its ID, in entries and in exceptions. **(call)** Nothing is stored anywhere, so no data has to be converted.

### The payment card

The item that holds the status of a payment becomes its card. It adds what later rows are compared with (amount, currency, expected fee, and the window, date and event ID of the capture), whether the payment is waiting or overdue, the row that settled it, and the windows that brought rows before the capture.

Every step below is one transaction, so its lines are written together or not at all.

| Step | Writes | Only if |
|---|---|---|
| Capture, no row known | Entry, card as waiting, line on the waiting list | There is no entry, and no card |
| Capture, with rows in its window or noted on the card | Entry, card without waiting | There is no entry, and the card has no capture |
| Row before its capture | The window of the row, noted on the card | The card has no capture |
| Correct row | Entry, card as settled. Takes the line off the waiting list, or closes the overdue exception | There is no settlement entry, and the card is as it was read |
| Wrong row | Card no longer waiting. Takes the line off the waiting list, or closes the overdue exception | The card is as it was read |
| Overdue | Card as overdue, takes the line off the waiting list, opens the exception | The card is still waiting |

If a condition fails, the card is read again and the step is decided again. The entry IDs stay `capture:<ref>` and `settle:<ref>`, so a payment can still be settled only once, ever.

### Posting a part

The payments of a part are independent of each other. For each reference:

1. Garbled references and captures that share a reference in the window are exceptions, as today.
2. The capture is posted. If another window has posted one, this one is a `duplicate_capture`, and the rows are compared with the capture on the card.
3. If there are only rows, the card is read. With a capture on it, the rows are decided against that. Without one, the rows are stored under the payment, their window is noted on the card, and each row becomes a `missing_in_ledger`.
4. If the capture found noted windows on its card, their rows are decided now, one window after the other, and their `missing_in_ledger` exceptions are closed.

Deciding is one pure function for a capture and the rows of one window. It is the core of today's `match`, so a row is judged by the same rules whether it is late or not.

After its payments, the part reads the latest date the system has seen. If its window is already 7 days older, the payments of the part that still wait are flagged at once. Then the part is recorded as posted.

- **Capture and row at the same moment.** The card decides. Either the row's window is noted first and the capture finds it, or the capture is first and noting is refused, so the row is decided against it. Noting comes after the rows are stored, so a noted window is complete.
- **A close that overtakes.** The capture can close a `missing_in_ledger` before the other window has opened it. Closing therefore writes the exception as closed even if it is not there yet, and opening never replaces one that exists.
- **Repeated parts.** A capture that is already posted still looks for noted windows on its card, because the first attempt may have stopped before them.
- **Many rows on one reference.** Rows that wait for a capture are items of their own, not a list on the card, so thousands of them do not meet the 400 KB limit.

### The day message

1. `record-events` stores the date, unless it already has a later one.
2. It sends one message for each of the 16 sections of the waiting list to the parts queue.
3. `post-parts` reads its section up to the date that is 7 days before the message, and flags each payment.

- The waiting list is sorted by date within each section, so nothing newer is read. A payment leaves the list when it is settled, flagged or finds a wrong row, so nothing is read twice.
- A repeated or older message changes nothing. A missed day is made up for by the next one.
- A section that stops part way continues where it stopped, because what it flagged has left the list.
- A window that is posted while a day message is handled cannot slip through. The part writes the waiting list and then reads the date, the message stores the date and then reads the list, and both reads are consistent. So at least one of the two sees the other.
- The local worker does the same in one go, without messages, as `CloseWindow` does next to `CloseInParts`.

200,000 payments that become overdue on one day are 12,500 for each section. At the rate measured on
AWS, about 220 posts a second for each function, that takes a minute of the 5 allowed. This is an
estimate. On one machine, the slowest of the 16 sections took 14.6 s in the
[benchmark](../benchmarks/milestone-3-late-payments.md), which is local and says nothing about AWS.

### Exceptions

An exception belongs to the window of the event that caused it: the row, the second capture, or for `missing_in_settlement` the capture. A cross-window `duplicate_row` names the row that settled the payment and the extra one, and a cross-window `duplicate_capture` names both captures.

An exception is open or closed. A closed one keeps its content and names the event that ended it. Closing is final: an unknown row cannot become unknown again, nor can a payment without a row. `missing_in_settlement` and `missing_in_ledger` are the only reasons that the system closes by itself.

### On AWS

- **Schedule.** One EventBridge schedule sends the day message to the events queue at 06:00 UTC, through a role that may only send to that queue and its dead-letter queue. If it cannot, the message goes to the dead-letter queue of the events queue, which has an alarm. It is in the stack of `record-events`, with the queue it writes to. **(call)**
- **No new function.** The three functions use all 10 parallel runs that a new account may have. `post-parts` takes a second kind of message instead.
- **Rights.** Taking a line off the waiting list is a delete, and until now no function could delete an item. `post-parts` gets that right only for keys that begin with `WAITING#`, so entries, cards and exceptions still cannot be deleted. Only AWS can show that this condition works as documented.
- **Setting.** The 7 days are an environment variable of `post-parts`, set with `-c waiting_days=<days>` at deployment. From 1 to 365. A new value applies to every payment flagged from then on, and does not take back what was flagged.

### Code

| Path | Changes |
|---|---|
| `domain` | `DayStarted`, the window date, evidence with its window, the card and its states, the decision for one capture and the rows of one window |
| `application` | Ports for the cards, the waiting list and the latest date. Opening and closing exceptions. Use cases for a day message (in one go, and in sections) and for flagging one section. The step that posts one payment, shared by `CloseWindow` and `PostPart` |
| `adapters/dynamodb` | The transactions above, the waiting list, the rows that wait for a capture |
| `synthetic` | Several windows with dates and day messages, with an answer key |
| `entrypoints` | The wiring, the second kind of message in `post-parts`, the benchmark option for late payments, and the AWS check, which dates its window with the day of the run, no longer expects an exception for a payment that waits, and sends a second small window with late payouts |
| `infra/cdk` | The schedule with its role, the setting, the right to delete |

Each port stays one role, and a use case takes only those it calls.

## Cost

At the prices of `eu-north-1` in December 2026, from the [results of milestone 2](../benchmarks/milestone-2.md#cost-of-the-200000-rows).

| For 200,000 payments | Extra write units | Extra cost |
|---|---|---|
| Settled in their own window | None | Under $0.01 |
| All settled in a later window | 800,000: a line on the waiting list, written and removed | About $0.55, on top of $2.57 |
| All overdue | 1,600,000: the line on the list, and flagging | About $1.10 |

These are estimates, without conflicts and for IDs of the usual length. The schedule adds one message a day, and the sections 16.

## Test data

The generator gains a history: several windows on different days, day messages, and an answer key that comes from the story chosen for each payment, never from the matcher. The stories:

- paid in its own window, in a later one, or after more than 7 days
- never paid and overdue, or never paid and still waiting at the end
- paid wrongly in a later window, wrongly and then correctly, or twice in different windows
- a row whose capture never comes, a garbled reference, and today's problems within one window

The answer key gives the status of every payment, whether it waits, and the open exceptions. For a payment paid twice it accepts either name. One reference captured in two windows is not in the history, because its result depends on the order. It has tests of its own.

## Proof

All of these run locally. CI runs all but the 200,000-row benchmark.

- **Replay across windows:** 10 shuffles of all events of 5 windows and their day messages give one result, equal to the answer key. 10 replays into one ledger change nothing, closed exceptions included.
- **Any order:** Hypothesis builds small histories where references repeat across windows, and compares the ledger with a simple model that works out the result from the set of events. The model is written from the table under [Rules](#rules) and shares no code with the matcher.
- **Every payment accounted for:** after every run above, each posted payment is in exactly one of the four states of [Done when](#done-when), and the waiting list agrees with the cards. No payment has two settlement entries. For every settled payment `provider_receivable` is zero.
- **Crash:** a real process is killed with SIGKILL after noting a window and before its exceptions, after a capture and before the rows noted for it, after the exception for a wrong row and before the card, in the middle of a section, and after storing the date and before sending the sections.
- **Contention:** through the client that imitates the AWS rule on conflicts, capture and row windows of the same payments are posted at the same moment, two correct rows race for each payment, and a day message runs while its payments are being settled.
- **Pipeline:** several windows and day messages go through the three real handlers, reordered and repeated.
- **Stack:** the schedule sends to the events queue only, its role may only send to that queue and its dead-letter queue, and the right to delete is limited to the waiting list.
- **Benchmark:** 200,000 payments captured in one window and paid in the next, then 200,000 that become overdue on one day. The results go into `docs/benchmarks/milestone-3-late-payments.md`, labelled as local, next to a repeat of the run of milestone 2, to show what the change costs a window without late payments.

## Known limits

- **References reused across windows:** no longer stop the second window, but the first one processed wins, as described under [The same result](#the-same-result).
- **Refunds** are still not handled. A negative row in a later window is an `amount_mismatch`.
- **Partial payouts** are not added up. Two rows of €50 for a sale of €100 are exceptions, and the payment is not settled.
- **A second capture beside a row.** If one window captures a reference twice and also brings a row for it, the row is part of the `duplicate_capture` and is not compared with a capture of an earlier window. That payment can then be flagged as `missing_in_settlement`, although a row exists.
- **A window dated far in the future.** A close event with a wrong date, such as 2072-01-01 in place of 2027-01-01, is accepted. Its payments without a row are not flagged until 7 days, the waiting days, after that date. Once the window is closed, a corrected close event is a `FactConflict`, with the same event ID or a new one. No money is wrong, and a row still settles each payment. Such a date is not refused: that would take a comparison with the latest day, and the result would then depend on the order of arrival.
- **Trust.** Whoever can write to the inbox can also send a day message. One with a date far in the future flags every waiting payment. The calendar never goes back, so from then on every new window counts as late, and its unpaid payments are flagged as soon as it is posted, until the item `CALENDAR` is corrected by hand. No money changes, and a row still settles each payment.
- **A contradiction in the ledger** (`PostingConflict`) on a waiting payment stops its section of the waiting list each day, and in the local worker, which does all sections in one go, also the sections after it. There is a dead letter each time, until the table is repaired. Payments behind it may not be flagged meanwhile.
- **Many rows on one reference.** All rows of one valid reference are posted one after the other by one thread, and the payments with the most facts come last. A part with thousands of rows on one unknown payment can exceed the 5 minutes and end as a dead letter, with some of the exceptions for that payment missing and no money affected. All other payments of the part are posted. Those among them that are overdue already are flagged by the next day message, as the part did not get that far. How many rows a second AWS takes is an estimate until measured. [Milestone 2](milestone-2-aws-ingestion.md) promised that 100,000 rows on one reference fit the time limit. This no longer holds for that many rows on an unknown payment. Nor does it for that many identical rows on a captured one: each opens a `duplicate_row`, one after the other and before the settlement is posted, so if the time runs out there, the payment is not settled. Sending the part again starts from the first row, so it does not help. The order counts the facts of the window only. If thousands of rows were kept for a payment before its capture came, that payment does not come last, and can hold up others of its part.
- **A refused change on AWS.** Not verified: that a transaction names a held card (`TransactionConflict`) also when another of its items failed its condition. AWS documents that the reasons are [ordered as the requested items](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TransactWriteItems.html) and that an item without an error has the code `None`. It does not state whether one exception names both. If it did not, a part could end as a dead letter with a false `PostingConflict`, never with a double post.
- **The AWS check** pays 10 waiting payments late. It sends no day message, so the schedule and the flagging are not checked there.
- **Not run on AWS.** Cost, speed, the schedule and the limited right to delete are checked there only at the next deployment. AWS documents that the right to delete is judged for each item of a transaction.

## Non-goals

The investigator agent, real provider formats, refunds, chargebacks, partial payouts, reversing entries, business days and holidays, resolving exceptions by hand, deploying.

## Failure even if it works

- A comparison that ignores more than the two cases named above.
- A waiting payment that no test looks at, because it is neither settled nor an exception.
- Closed exceptions that disappear.
- Estimates shown as measurements.

## Left to the builder

Names of ports, use cases, functions and attributes, the key layout apart from the prefix `WAITING#`, the JSON of the new message, how the tests swap the names of two correct rows, and the options of the benchmark.
