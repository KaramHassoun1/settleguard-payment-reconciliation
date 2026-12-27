# Milestone 1 benchmark

Local results. Not a measure of AWS throughput.

## What each stage does

| Stage | What is timed | Where it runs |
|---|---|---|
| generate | Build one window of seeded captures, settlement rows and the answer key | In memory |
| match | The matcher on that window, median of 3 runs | In memory |
| record | `record_fact` for every capture and row, 8 threads, one transaction each | DynamoDB Local |
| post | All of `close_window`: count the facts, freeze the window, load them, match, post the entries, store the exceptions, 8 threads | DynamoDB Local |

`generate` and `match` run on `--rows`. `record` and `post` run on a separate data set of
`--post-rows`. The benchmark calls the use cases directly, so the queue and the worker loop are not
timed.

## Checks

- **Answer key:** the matcher's exceptions on all rows, and the exceptions stored in DynamoDB,
  equal the ones the generator planted.
- **Trial balance:** debits equal credits in each currency across every stored entry.
- **Entries posted:** the ledger holds as many entries for the sample as the matcher's result on
  the generated sample calls for: one per capture with a unique reference and one per clean match.
- **Double posts:** a window of 1,000 rows (fewer if `--post-rows` is smaller) is closed twice, and
  two things are counted during the second close: the entries it writes, which the ledger reports
  after each successful new write, and the entries it adds to the table. The larger count is
  reported, and anything above 0 fails. Counting stored entries alone would miss a write that
  replaces an entry, because entry IDs are deterministic.

The command exits with status 1 if any check fails. `--json` also writes the results, with the run
date (UTC), the total time, the size of the window closed twice and the number of matching runs.

## Environment

- Apple M3 Max, 14 CPUs, Darwin 27.2.0 arm64
- Python 3.13.18
- DynamoDB Local 3.3.2, in memory, in Docker on the same machine (the Docker VM has 8 GB)

## Default run: 200,000 rows matched, 20,000 rows recorded and posted

```sh
uv run python -m settleguard.entrypoints.bench
```

Seed 1. Run on 2026-12-27.

| Stage | Rows | Handled | Seconds | Rate |
|---|---|---|---|---|
| generate | 200,000 | 200,000 rows | 0.97 | 205,826 rows/s |
| match | 200,000 | 200,000 rows | 1.32 | 151,948 rows/s |
| record | 20,000 | 39,802 facts | 20.65 | 1,928 facts/s |
| post | 20,000 | 38,590 entries | 24.89 | 1,550 entries/s |

The post rate counts entries only, but its time covers the whole close.

| Check | Result |
|---|---|
| Answer key | ok |
| Trial balance | ok |
| Entries posted | ok, 38,590 of 38,590 expected |
| Double posts | 0 |

The whole command took 69 seconds, which includes checks that are not timed above.

This is a single run on a developer machine. Expect the DynamoDB stages to move by several percent
between runs.

## Sign-off run: 200,000 rows recorded and posted

Not run yet. Matching has run on 200,000 rows. Recording and posting have run on 20,000.

```sh
uv run python -m settleguard.entrypoints.bench --post-rows 200000 --json sign-off.json
```

<!-- SIGN-OFF RESULTS: replace this table's blanks and the "Not run yet" line above, and update README.md. -->

| Stage | Rows | Handled | Seconds | Rate |
|---|---|---|---|---|
| generate | | | | |
| match | | | | |
| record | | | | |
| post | | | | |

| Check | Result |
|---|---|
| Answer key | |
| Trial balance | |
| Entries posted | |
| Double posts | |
