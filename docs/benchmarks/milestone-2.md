# Milestone 2 benchmark

Local results. Not a measure of AWS throughput. The stack has not run on AWS yet.

## What each stage does

| Stage | What is timed | Where it runs |
|---|---|---|
| generate | Build one window of seeded captures, settlement rows and the answer key | In memory |
| match | The matcher on that window, median of 3 runs | In memory |
| record | `record_fact` for every capture and row, 8 threads. Each fact is looked up, then written in one transaction | DynamoDB Local |
| post | `close_in_parts`, then `post_part` for one part after the other, 8 threads | DynamoDB Local |

Two steps of `post` are also timed on their own, because on AWS each of them has to finish within
the time limit of a function:

| Step | What is timed |
|---|---|
| close | `close_in_parts`: count the facts, freeze the window, count again, and list the parts |
| part | `post_part`: load the facts of one part, match them, post the entries, store the exceptions, and record the part as posted |

`generate` and `match` run on `--rows`. `record` and `post` run on a separate data set of
`--post-rows`. `--facts-per-part` sets about how many facts a part has. 10,000 is also what the
stack uses. Without the option, the window is closed in one go, as in
[milestone 1](milestone-1.md).

The benchmark calls the use cases directly. S3, SQS and the Lambda handlers are not timed, and the
messages for the parts are kept in memory. On AWS up to 3 parts are posted at the same time.

## Checks

- **Answer key:** the matcher's exceptions on all rows, and the exceptions stored in DynamoDB,
  equal the ones the generator planted.
- **Trial balance:** debits equal credits in each currency across every stored entry.
- **Entries posted:** the ledger holds as many entries for the sample as the matcher's result on
  the generated sample calls for: one per capture with a unique reference and one per clean match.
- **Double posts:** a window of 1,000 rows is closed again in parts, which skips the parts that are
  recorded as posted. It is then closed once more in one go, which tries to post every entry a
  second time. Two things are counted meanwhile: the entries that are written, and the entries that
  are added to the table. The larger count is reported, and anything above 0 fails.

The command exits with status 1 if any check fails. `--json` also writes the results to a file.

## Environment

- Apple M3 Max, 14 CPUs, Darwin 27.2.0 arm64
- Python 3.13.18
- DynamoDB Local 3.3.2, in memory, in Docker on the same machine (the Docker VM has 8 GB)

## Sign-off run: 200,000 rows recorded, and posted in parts

```sh
uv run python -m settleguard.entrypoints.bench --post-rows 200000 --facts-per-part 10000
```

Seed 1. Run on 2026-12-28.

| Stage | Rows | Handled | Seconds | Rate |
|---|---|---|---|---|
| generate | 200,000 | 200,000 rows | 1.15 | 174,614 rows/s |
| match | 200,000 | 200,000 rows | 1.10 | 181,885 rows/s |
| record | 200,000 | 397,966 facts | 375.87 | 1,059 facts/s |
| post | 200,000 | 385,944 entries | 310.19 | 1,244 entries/s |

The post rate counts entries only, but its time covers the close and all parts.

| Step | Seconds | Time limit of its function on AWS |
|---|---|---|
| close | 5.4 | 60 s (`RecordEvents`) |
| slowest of 40 parts | 8.0 | 300 s (`PostParts`) |

| Check | Result |
|---|---|
| Answer key | ok |
| Trial balance | ok |
| Entries posted | ok, 385,944 of 385,944 expected |
| Double posts | 0, from closing the 1,000-row window again |

The whole command took 885 seconds, which includes checks that are not timed above.

This is a single run on a developer machine, with some light work running beside it. The distance to
the time limits is no proof for AWS: every call there goes over a network, a function has one CPU,
and DynamoDB can throttle.

The record rate cannot be compared with that of milestone 1. Since then every fact is looked up
before it is written, so that repeated facts do not get in the way of closing a window.

## Results on AWS

None yet. The [first run on AWS](../aws.md#first-run) measures the time until the window is posted,
the conflicts, the throttling, and the write units with their cost. Its results belong here, next to
the estimates of the [design](../design/milestone-2-aws-ingestion.md#cost).
