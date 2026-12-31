# SettleGuard Milestone 2: AWS ingestion and posting

Status: approved 2026-12-28. Items marked **(call)** were settled while writing this up. The system was one stack here. Since 2026-12-31 it is five for each environment, see [Stacks on AWS](../architecture.md#stacks-on-aws).

## Intent

Milestone 1 proved on one machine that the same events always give the same ledger and that a crash never double-posts. Milestone 2 runs the same core on AWS: files arrive in S3, SQS carries the events, Lambda records and posts them, and DynamoDB holds the ledger. The claim to keep is the same one, now with many workers at once, unordered delivery and a time limit on every worker.

## Done when

1. A file of events put in the inbox becomes a ledger whose hash equals the one milestone 1 gives, with events reordered, repeated and split over any number of files.
2. A 200,000-row window posts in parts on DynamoDB Local, every part far faster than Lambda's time limit requires, and a worker killed in the middle of a part never double-posts. Whether AWS is fast enough is measured in the first run there.
3. Thousands of rows that share one payment reference are stored and posted.
4. Many writers on one window finish with the right ledger while transactions conflict.
5. The CDK stack synthesizes, and tests check its cost and safety rules.
6. All of the above runs without an AWS account. CI runs everything except the 200,000-row benchmark.

Deploying is a separate step, taken only with the project owner's explicit approval. [First run on AWS](#first-run-on-aws) describes it. Until then the documents say that the stack has not run on AWS.

## Rules

The rules of milestone 1 hold. No rule in `domain` changes. For this milestone:

- Tests and CI never use AWS or real credentials. Only the deploy commands and the AWS check do. `CLAUDE.md` gets this wording, because it now forbids any real endpoint.
- Nothing runs or bills by the hour: no NAT Gateway, VPC, provisioned concurrency or provisioned capacity.
- One command removes the whole system. Only the budget and the CDK's own `CDKToolkit` stack stay.

## Approaches

### Posting a window within the time limit

| Approach | Trade-off |
|---|---|
| **Split by payment reference; each part matches its own payments (chosen)** | Part messages have a fixed size, and parts run at the same time without touching the same items. Each part reads through the whole window, which adds about 4% to the cost at 200,000 rows and grows with the square of the window. |
| One worker with a cursor that hands over to the next | One message at a time, but posting is sequential, and every step matches the whole window again. |
| Match once and store the result in pieces | Reads the window once, but adds a second copy of the facts that has to be kept consistent. |
| Step Functions or durable functions | Tracks progress for us, but adds a service, a price per step and a second retry model beside SQS. Milestone 3 may need one for human approval. |

Splitting is safe because the matcher decides each payment reference from the events that carry that reference and nothing else. Matching the parts separately therefore gives the same result as matching the whole window. A property test holds the matcher to this.

### Feeding events to the workers

| Approach | Trade-off |
|---|---|
| **One SQS message per event (chosen)** | Keeps the model milestone 1 proved: any order, any repetition, and a bad event set aside on its own. About $0.06 of SQS requests per 200,000 rows. |
| One message per slice of a file | Fewer messages, but one bad row then affects its slice, and the rules for one message no longer apply as they are. |

### Keeping facts out of a closed window

Each fact is written in a transaction that also checks a gate item. On AWS, two transactions that include the same item at the same time conflict, even if both only check it, so gates limit how many facts can be written at once.

| Approach | Trade-off |
|---|---|
| **More gates and a limit on writers (chosen)** | Small change, and closing stays one atomic step. Some conflicts remain and are retried. |
| Many facts in one transaction | Half the cost and few conflicts, but one repeated fact cancels the whole group, and facts no longer pass through `handle_message` one by one. |
| No gate; take a snapshot at close | A quarter of the write cost, but a fact that arrives during the snapshot is hard to classify as in or late. Milestone 1 rejected a similar scheme for that reason. |

## Design

```
S3 inbox/ -> files queue -> split-file -> events queue -> record-events -> facts
                                              ^    |            |
                                              +----+            +-- close event, window complete:
                                         close event waits          freeze, then one message per part
                                                                                |
                         ledger, exceptions <- post-part <- parts queue <-------+
```

Every queue is a standard SQS queue with its own dead-letter queue. All state is in one DynamoDB table with the key layout of milestone 1.

### Files

- A file is JSON Lines under `inbox/`, named `*.jsonl`: one event per line, in the encoding milestone 1 already uses. Captures, rows and close events may be mixed, and split over any number of files. Real provider formats stay out of scope.
- `split-file` streams the file and sends each line that is not blank as one message. It does not interpret the lines.
- A line that SQS cannot carry (over 1 MiB, not UTF-8, or with characters SQS refuses) goes to the dead-letter queue of the events queue, cut to size and escaped, with the file name, line number and reason.
- `SendMessageBatch` can succeed for some messages and fail for others. The failed ones are sent again, and the file fails if they still do not go through.
- A file that fails half way is split again from the start. That repeats events, which leaves the ledger as it is and costs one read per repeated fact.
- Every file needs a new name. If a file is replaced before it is split, its old events are never sent, and the window stays incomplete.
- S3 sends a test message when notifications are set up. It is acknowledged and ignored. Object keys arrive URL-encoded.

### Recording events

`record-events` calls `handle_message` for each message in a batch, on 4 threads, and reports results per message:

| Result | Action |
|---|---|
| Done | Acknowledged |
| Close event that must wait | A copy is sent with a delay and a count of its waits, then the original is acknowledged |
| One of `PERMANENT_ERRORS` | Sent to the dead-letter queue with the reason from `dead_letter_reason`, then acknowledged |
| Any other error | Logged and reported as failed. SQS delivers it again, and moves it to the dead-letter queue after 5 receives |

- Sending comes before acknowledging, so a crash in between repeats a message and never loses one.
- `handle_message` takes the action for a close event as a parameter instead of a ledger. The local worker passes `close_window`. The Lambda passes the use case that closes in parts. Everything else about it stays. **(call)**
- A waiting close event is a new message, so waiting does not use up the 5 receives, which are for errors. Delays start at 30 seconds and double up to 15 minutes, the longest SQS allows. After about 24 hours it goes to the dead-letter queue as incomplete, without its count, so that sending it back starts the wait again. **(call)**
- Lambda sees this waiting as a recursive loop and by default stops it after about 16 rounds, or 3 hours. That protection is switched off for `record-events` only, and the count of waits takes its place. Even if the count failed, a close event could come back only once per 30 seconds. **(call)**
- A reason is escaped and shortened before it is sent, because it can quote text that SQS refuses or that makes the message too large.
- Dead letters are kept for 14 days. To send them back, the destination queue must be named, since SQS does not know the origin of messages that our code put there.

### Posting in parts

1. The close event finds the expected counts, freezes the window and counts again, with the same errors as in milestone 1.
2. The window is split into `ceil(facts / 10,000)` parts, and at least one. A payment belongs to a part by a SHA-256 hash of its reference, so every worker agrees.
3. One message per part, holding only the window ID, the part's number and the number of parts, goes to the parts queue.
4. `post-part` loads the facts of its part, matches them, posts captures, then settlements, then exceptions, and finally records that the part is posted.

- A capture and its settlement are always in the same part, so parts can run in any order.
- A part that is repeated or restarted finds its earlier entries and continues, as a repeated close does in milestone 1.
- If the close event is delivered again, only parts not yet recorded as posted are sent. A window is finished when all its parts are recorded.
- A part that hits a permanent error stops and goes to the dead-letter queue with the reason. The other parts still post. In milestone 1 the same error stops the rest of the window.
- Each stored fact carries the hash of its reference as a number, and a part is a range of that number. DynamoDB filters on it, so a part reads through the window but receives only its own facts.
- `close_window` stays for the local worker and the benchmark, and shares the freezing and posting steps with the new use case.

A part of 10,000 facts needs 33 posts a second to finish within the 5 minute limit. The local benchmark reaches about 1,400 with 8 threads. The rate on AWS is not known yet.

### The 400 KB item limit

Only an exception can outgrow an item, because it lists every event behind it. An exception with more than 1,000 evidence IDs is stored as several items of up to 1,000 IDs each, at most about 130 KB. The extra items are written first and the main item last, so an exception that can be read is complete. Its ID and content stay as they are, and the reader puts the pieces together. This fixes the local worker too.

All events that share a reference stay in one part, however many there are, because the matcher needs them together. 100,000 rows on one reference would still fit the time limit at 350 writes a second. Beyond what fits, the part fails visibly in the dead-letter queue.

### Contention

**Window gates.** With 16 gates and 20 writers at work, up to 71% of first attempts would meet another writer on the same gate. The design uses 99 gates, the most that fit in one transaction with the window item, which lowers that to 17%. Facts stay spread over 16 partitions, because reading a window queries each of them. The 20 writers are 5 functions with 4 threads each. That also suits a new on-demand table, which starts at 4,000 writes a second: 1,000 facts a second at 4 write units each.

**Repeated facts.** Closing writes all 99 gates at once, so any fact being written to that window at the same moment makes it start over. Once the counts are complete, only repeats can be in the way, but a file that is split twice sends hundreds of thousands. A fact is therefore looked up first with a consistent read. A repeat is recognised there and never touches a gate, at one read unit instead of four write units. The transaction still decides when two copies of a new fact race.

**Conflicts and throttling.** `transact` already retries conflicts with growing, random delays. It will also retry a transaction cancelled for throttling, which the AWS SDK does not do. A message that still fails comes back through SQS.

**Posting.** Parts never share a payment, so conflicts appear only when the same part is delivered twice at once. The conditions then decide, as before.

**Testing without AWS.** Injected errors show that one retry works, not that many writers finish. The tests add a client that imitates the AWS rule in front of DynamoDB Local: it remembers the items of every transaction in progress and cancels any other that includes one of them. Many threads then compete for real, and the ledger hash must match. The imitation follows the AWS documentation, and holds the items for the whole call, which is stricter than AWS. The first run on AWS checks it against the `TransactionConflict` metric, which DynamoDB publishes at no cost.

### Lambda and queue settings

| | split-file | record-events | post-part |
|---|---|---|---|
| Messages per call | 1 | 10 | 1 |
| Functions at once, at most | 2 | 5 | 3 |
| Threads | 8 | 4 | 8 |
| Time limit | 5 min | 1 min | 5 min |
| Queue visibility timeout | 30 min | 6 min | 30 min |

- Python 3.13 on arm64 with 1,769 MB, which gives one full CPU. To be tuned after measuring.
- The limits add up to 10, because new AWS accounts can start with only 10 concurrent Lambda executions. They are set on the event sources, so excess messages wait in the queue.
- Visibility is six times the time limit, as AWS advises. A killed worker's message therefore returns after up to 30 minutes.
- Failed calls to DynamoDB, SQS and S3 time out in seconds, not the SDK's default of a minute, so that one stuck connection does not use up a function's time.
- The function package is the `src` folder. `boto3` comes from the Lambda runtime. Only operations that have existed for years are used, so its version does not matter. **(call)**

### Safety

- Each function's role lists the actions and resources it needs. No function may delete items or scan the table.
- The bucket blocks public access. The bucket and queues refuse connections without TLS and use the free default encryption.
- No function writes to the bucket, so a file cannot trigger itself.
- Each dead-letter queue has an alarm that sends one email when the queue stops being empty. More messages send nothing until it has been emptied.
- The alert address is given at deploy time and never stored in the repository.
- CI has no AWS credentials.

### Code

| Path | Adds |
|---|---|
| `application` | Splitting a window, closing in parts, posting a part, splitting a file, the waiting rule. Ports for sending messages and reading files. The fact store port gains loading a part and recording posted parts. |
| `adapters/dynamodb` | A client for AWS, 99 gates, the reference hash on facts, part records, exceptions over several items |
| `adapters/sqs`, `adapters/s3` | Sending messages, reading a file line by line |
| `entrypoints` | The three Lambda handlers, and the AWS check |
| `infra/cdk` | The CDK app: one stack for the system, one for the budget. Python, in its own dependency group, with the CDK command pinned in a `package.json`. |

Handlers only translate between Lambda's events and the use cases. The import rules stay, and `application` stays free of AWS libraries. `infra/cdk` is outside the package, under the same lint and type checks. **(call)**

## Cost

Prices are for `us-east-1`, from the AWS price list in December 2026. Sizes come from the generator: 165 bytes per fact and 325 per entry.

| | 1,000 rows | 200,000 rows |
|---|---|---|
| Recording facts, 4 write units each | $0.005 | $1.00 |
| Posting entries, 4 write units each | $0.005 | $0.97 |
| Conflicts, up to about a fifth of recording | $0.001 | $0.20 |
| Reads, Lambda, SQS and S3 | under $0.01 | about $0.35 |
| **Total** | **about $0.02** | **about $2.50** |

These are estimates before free allowances. A deployed but idle stack costs under $2 a month: polling three queues, three alarms and storage.

**Budget alert.** A budget of $10 a month sends an email at 25%, 50% and 100% of actual spend. It ignores credits, because a new account's free credits would otherwise hide the spending. The amount and address are parameters. AWS updates budgets a few times a day, so this is a warning and not a limit. What limits spending is the design: every retry and every wait ends, and concurrency is capped.

**Teardown.** `cdk destroy SettleGuard` removes the table, queues, functions, logs and the bucket with its files. All data is synthetic, so nothing is kept. Logs expire after a week in any case. The CDK adds helper functions of its own for some features, and their logs would outlive the stack and never expire. S3 notifications are therefore set on the bucket directly, which needs no helper, and the helper that empties the bucket gets a log group inside the stack. The AWS check has a mode that lists anything left behind. Two things stay on purpose: the budget, and the small `CDKToolkit` stack that `cdk bootstrap` creates once per account.

## Proof

All of these run locally, against DynamoDB Local. CI runs all but the benchmark.

- **Parts equal the whole:** Hypothesis compares matching a window with matching its parts, for any number of parts.
- **Pipeline:** files go through the three real handlers. A simulated standard queue between them reorders, repeats and redelivers messages. The hash equals that of milestone 1's `close_window`.
- **Crash:** a real process posting a part is killed with SIGKILL before a write, after a write and before recording the part. After redelivery the hash equals that of a run without a crash. The same is done to a close event while it is sending its parts.
- **Contention:** 20 threads record one window through the conflicting client, two workers post the same part at once, and a window closes while its facts are redelivered without a pause.
- **Benchmark:** the benchmark command also closes a window in parts and reports the slowest part. A run with 200,000 rows on DynamoDB Local is recorded in `docs/benchmarks/milestone-2.md`, labelled as local.
- **Item limit:** 5,000 rows with IDs of the maximum length share one reference.
- **Queues and files:** the S3 and SQS adapters run against `moto`, which imitates both inside the test process. Partly failed batches are injected.
- **Stack:** tests read the synthesized template. They fail if there is a VPC, NAT Gateway, provisioned capacity or provisioned concurrency; a queue without a dead-letter queue; a dead-letter queue without an alarm; a visibility timeout under six times the function's limit; an event source that does not report failures per message; recursion protection off anywhere but `record-events`; a function, including the CDK's helpers, without a log group in the stack; a log group that never expires; a resource that survives teardown; or a wildcard action in the role of one of our functions.

## First run on AWS

Each step needs the project owner's go-ahead and an AWS account.

1. `cdk bootstrap`, then deploy the budget stack and check that the alert address is right.
2. Deploy the system. Run the AWS check with 1,000 rows. Destroy it, and list what is left.
3. If the measured cost is close to the estimate, do the same with 200,000 rows.

The AWS check uploads a generated window, shuffled and with repeats, waits until every part is posted, and compares the ledger with the expected one. It reports the time taken, conflicts, throttling and the write units consumed, with their cost next to the estimate. The results are added to `docs/benchmarks/milestone-2.md`, next to the local ones.

Only AWS can show the real conflict rate, throughput, throttling and cost, and that the roles grant enough.

## Known limits

- **File size.** A file must be split within 5 minutes, estimated at about a million lines. Larger windows can use several files.
- **Window size.** Designed for 200,000 rows, and tested at that size only on DynamoDB Local. Reads grow with the square of the window. Far beyond that size, an index on the reference hash would be the next step.
- **Trust.** Anyone who can write to the inbox can add captures as well as rows. Separate upload rights for our books and the provider belong with real provider formats.
- **Declared counts, references reused across windows, refunds:** as in milestone 1.

## Deferred items from milestone 1

| Item | Now |
|---|---|
| Thousands of rows on one reference | Fixed here |
| No receive limit on the queue | SQS provides it on AWS. The local queue stays without one. |
| Conflicts only tested with injected errors | Contention tests here, real conflicts in the first run on AWS |
| No crash test for a close in the middle of a run | Covered by the crash tests for parts |
| No test races settlements with different entry IDs | Added to the contention tests |
| Import check covers only three libraries | The AWS client is still `boto3`, so the check still covers it. Unchanged. |
| Ledger reads scan the whole table | Unchanged. No Lambda scans. |
| Exception IDs with line breaks, failed SQLite commit, leftover benchmark table | Unchanged. The first is a domain rule, the others are local only. |

## Non-goals

Real provider formats, refunds, chargebacks, resolving exceptions, dashboards, failure drills on AWS, several AWS accounts or Regions, deploying from CI.

## Failure even if it works

- A test that passes because the imitation of AWS is kinder than AWS, without the documents saying so.
- Estimates shown as measurements.
- Anything that keeps billing after teardown.

## Left to the builder

Names of modules, functions and attributes, the log format, how tests simulate the queue, and the command-line options of the AWS check.
