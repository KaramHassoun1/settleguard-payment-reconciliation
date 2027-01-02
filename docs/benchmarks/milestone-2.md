# Milestone 2 benchmark

Local results first, which are not a measure of AWS throughput. Then the [results on
AWS](#results-on-aws).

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
uv run python -m entrypoints.bench --post-rows 200000 --facts-per-part 10000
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

The [AWS check](../aws.md#4-check-it-with-1000-rows) ran twice on 2026-12-31, against newly deployed
stacks in `eu-north-1`, with the code of commit `39e84bb`. It uploads a generated window, waits
until the window is posted, and compares the ledger with the expected one.

```sh
uv run python -m entrypoints.aws_check run --rows 1000
uv run python -m entrypoints.aws_check run --rows 200000
```

| | 1,000 rows | 200,000 rows |
|---|---|---|
| Events uploaded, in random order | 2,093 | 417,865 |
| of which repeats | 99 | 19,898 |
| Journal entries | 1,930 of 1,930 expected | 385,944 of 385,944 expected |
| Exceptions | 91 of 91 expected | 16,026 of 16,026 expected |
| Ledger digest | equal to the expected one | equal to the expected one |
| Trial balance | ok | ok |
| Failed messages, dead letters | 0, 0 | 0, 0 |
| Posted after | 44 s | 36 min 10 s |
| Write conflicts, all retried | 51 | 9,594 |
| Throttled writes, all retried | 0 | 123 |
| Write units | 16,188 | 3,190,810 |

The digest is a hash over every journal entry, payment status and exception of the window. A payment
that is posted twice, or not at all, changes it.

The expected ledger comes from the generated data, through the same matcher that runs on AWS. So the
check shows that repeats, disorder, conflicts and throttling changed nothing. That the matcher finds
the right exceptions is shown by the answer key in the local runs above.

These are single runs. An earlier one with 1,000 rows on the same day, before the stacks were
renamed, passed with the same counts of entries, exceptions and conflicts. The account allows 10
functions at once, and the stacks use all of them: 5 for `record-events`, 3 for `post-parts` and 2
for `split-files`.

### How the 200,000 rows went through

| Phase | Time (UTC) | Took | Rate |
|---|---|---|---|
| Record the events | 16:47:20 to 17:11:28 | 24 min 8 s | 289 events/s |
| Wait for the close event to look again | to 17:13:31 | 2 min 3 s | |
| Post the 40 parts | to 17:23:17 | 9 min 46 s | 659 entries/s |

The close event came before all the others were recorded. It waited 3 times, and closed the window
at its fourth attempt.

```mermaid
%%{init: {"themeVariables": {"xyChart": {"plotColorPalette": "#257de0"}}}}%%
xychart-beta
    title "Events waiting in the queue, in thousands"
    x-axis "Minutes since 16:47 UTC" 0 --> 36
    y-axis "Thousand events" 0 --> 400
    line [0, 265, 378, 372, 354, 330, 313, 304, 286, 268, 242, 222, 213, 193, 181, 165, 135, 118, 103, 92, 67, 56, 39, 16, 11, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
```

```mermaid
%%{init: {"themeVariables": {"xyChart": {"plotColorPalette": "#257de0"}}}}%%
xychart-beta
    title "Write units per second"
    x-axis "Minutes since 16:47 UTC" 0 --> 36
    y-axis "Write units per second" 0 --> 4000
    line [799, 1225, 953, 1221, 1215, 1167, 1174, 1190, 1200, 1186, 1180, 1153, 1162, 1151, 1109, 1111, 1134, 1075, 1099, 1099, 1032, 1041, 1042, 1021, 432, 0, 1266, 2634, 1907, 2308, 2426, 2759, 3397, 2351, 3563, 2781, 616]
```

**Throttling.** All 123 throttled writes, and most of the 68 throttled reads, fall in minutes 26 and
27. That is when posting starts and the write rate more than doubles. CloudWatch counts all of them
under the limit of a single partition of the table, not under a limit of the table or the account.
Later minutes wrote more, up to 3,563 units per second, without a throttled write.

**Conflicts.** All of them happened while recording, none while posting. The write units are 1.8%
above the estimate without conflicts. The design allowed for about a tenth.

**Speed.** The 5 functions that record events were busy for only half of that time. A call recorded
10 events in 85 ms on average, and then its function waited 88 ms for the next call. The queue was
never empty, every call was full, and neither Lambda nor the writes to the table were throttled.

Larger batches do not remove the wait. With batches of 40, tried the same day with 20,000 rows, a
call took 267 ms and the wait 322 ms. In both cases the wait is 80 to 88 ms for every 10 events. That
fits how SQS works: one request fetches at most 10 messages. AWS does not show what its trigger does
in that time, so this is a conclusion and not a measurement. The check passed with the same share of
conflicts, but recording rose only from about 300 to 340 events a second. The stacks stay with
batches of 10, which need a shorter time limit, so a failed event is tried again sooner.

### Distance to the limits

| Step | Slowest | Time limit |
|---|---|---|
| Split a file of about 104,000 lines | 29.6 s | 300 s |
| Record up to 10 events, or close the window | 11.5 s | 60 s |
| Post one of the 40 parts | 51.3 s | 300 s |

No function used more than 116 MB of its 1,769 MB. The slowest recording was one of 4 calls that
took 8 to 12 seconds in the same moment, at 16:49. Half of the calls took under 80 ms. What held up
those 4 is not known.

### Cost of the 200,000 rows

| | Used | Cost |
|---|---|---|
| Writes to the table | 3,190,810 units | $2.14 |
| Reads of the table, including those of the check | 1,859,306 units | $0.25 |
| Lambda | 41,846 calls, 5,043 seconds at 1,769 MB | $0.12 |
| SQS | about 130,000 requests, estimated from the batches | $0.05 |
| Logs | 21 MB | $0.01 |
| **Total** | | **about $2.57** |

This is the measured use at the list prices of `eu-north-1` in December 2026, before free
allowances. It is not taken from the bill. S3 adds less than a cent. The estimate for this Region
was [about $2.70](../aws.md#what-it-costs).

### Data

- Output of the checks: [1,000 rows](aws/2026-12-31-1000-rows.json),
  [200,000 rows](aws/2026-12-31-200000-rows.json), and
  [20,000 rows in batches of 40](aws/2026-12-31-20000-rows-batches-of-40.json)
- Queues, functions and table [minute by minute](aws/2026-12-31-200000-rows-timeline.csv) for the
  200,000 rows, from CloudWatch. The table reads after 17:23 are the check reading the ledger.

CI does not run this check, because it needs deployed stacks and costs money each time. It is run by
hand, and new results are added here.
