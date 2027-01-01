# Milestone 3 benchmark: late payments

Local results, not a measure of AWS throughput. The page answers two questions. Does the waiting
list slow down normal payments? And how long do late and overdue payments take?

A payment without a row in its own window goes on the waiting list, and leaves it when a row comes
or when it is flagged as overdue. A payment that is paid in its own window never goes on the list.
The old stages and checks are explained in the [benchmark of milestone 2](milestone-2.md).

## What the new stages time

`--late-payments 200000` adds four stages. Take one payment of EUR 20.00, sold on 1 January, with
an expected fee of EUR 0.88.

| Stage | What is timed | The example |
|---|---|---|
| sales | Close a window of 200,000 sales in parts, and post the parts | The sale is posted and goes on the waiting list |
| payouts | The same for the window of the next day, with one row for each of those sales | A row of EUR 20.00 settles it, and it leaves the list |
| unpaid | The same for a window of 200,000 other sales, which no row ever pays | As in sales |
| flag | One day message, 7 days after those sales, and all 16 sections of the waiting list, one after the other | A payment from unpaid is flagged as `missing_in_settlement` and leaves the list |

The times of sales, payouts and unpaid leave out recording the facts. As in milestone 2, the
benchmark calls the use cases directly, with 8 threads, and keeps the messages in memory.

sales and payouts share one table. unpaid and flag share another, which is created after the first
is deleted.

## Checks

- **Entries:** every journal entry is compared as a whole, with its kind, lines and evidence,
  against entries built from the generated data. None may be missing, extra or repeated.
- **After the payouts:** no exception is open, and nothing is on the waiting list.
- **After the day message:** the exceptions are exactly the expected ones, each of them once, the
  entries are those of the sales alone, and nothing is on the waiting list.

## Environment

- Apple M3 Max, 14 CPUs, Darwin 27.3.0 arm64
- Python 3.13.18
- DynamoDB Local 3.3.2, in memory, in Docker on the same machine. The Docker VM has 8 GB, and the
  container used at most about 3.9 GiB.

Both commands ran on 2027-01-01 with seed 1, one after the other, with an editor open and nothing
else heavy beside them.

## Normal payments: the run of milestone 2 again

```sh
uv run python -m entrypoints.bench --post-rows 200000 --facts-per-part 10000
```

| | Milestone 2, 2026-12-28 | Now | Difference in time |
|---|---|---|---|
| generate | 1.15 s | 1.10 s | -4% |
| match | 1.10 s | 1.44 s | +31% |
| record, 397,966 facts | 375.87 s | 377.74 s | +0.5% |
| post, 385,944 entries | 310.19 s | 327.83 s | +6% |
| slowest of 40 parts | 8.0 s | 8.4 s | +5% |
| close | 5.4 s | 5.6 s | +4% |
| whole command | 885 s | 956 s | +8% |

All checks passed: the answer key, the trial balance, 385,944 of 385,944 entries, and no double
post.

Posting took 6% longer. Single runs differ by some percent anyway, so the small differences prove
nothing by themselves. The macOS version differs too: Darwin 27.2.0 then, 27.3.0 now.

match differs by far more. The matcher now groups the facts by payment and decides each payment in
a function of its own, which may explain the difference. That was not measured.

## Late and overdue payments

```sh
uv run python -m entrypoints.bench --post-rows 20 --facts-per-part 10000 --late-payments 200000
```

| Stage | Payments | Handled | Seconds | Rate |
|---|---|---|---|---|
| sales | 200,000 | 200,000 entries | 171.18 | 1,168 entries/s |
| payouts | 200,000 | 200,000 entries | 264.27 | 757 entries/s |
| unpaid | 200,000 | 200,000 entries | 172.32 | 1,161 entries/s |
| flag | 200,000 | 200,000 payments | 223.34 | 895 payments/s |

| Step that one function does on AWS | Slowest here | Time limit on AWS |
|---|---|---|
| Close one of the three windows | 2.9 s | 60 s (`RecordEvents`) |
| Post one of 60 parts, 20 in each of the three windows | 13.9 s | 300 s (`PostParts`) |
| Flag one of 16 sections | 14.6 s | 300 s (`PostParts`) |

| Check | Result |
|---|---|
| After the payouts | ok: 200,000 of 200,000 settlements, entries as expected, 0 open exceptions, 0 waiting |
| After the day message | ok: 200,000 of 200,000 exceptions, entries as expected, 0 waiting |

The whole command took 1,803 seconds, which includes recording the facts and the checks. Its lines
for record, post, close and parts describe only its sample of 20 rows, so they are left out.

### Why payouts take longer than sales

From the code, for each payment:

| | Reads of the card | Written in one transaction |
|---|---|---|
| A new sale | none | new card, capture entry, new line on the waiting list |
| A payout for a waiting payment | one, consistent | changed card, settlement entry, removal of the line |

A new sale is written without reading first, because nearly every payment is new when its capture
comes. A payout has to read the card to learn what was sold. A payout also writes a larger entry and
deletes a line, and it goes into a table that already holds the sales, while sales and unpaid start
on an empty one. So the extra read makes up part of the difference. That is an inference: nothing
separates it from the others, and the single calls were not timed.

## What this does not show

These are one run of each command on a developer machine. They are no proof for AWS, where every
call goes over a network, a function has one CPU, and DynamoDB can throttle.
