"""Benchmark the local core and check what it wrote.

    python -m entrypoints.bench [--rows N] [--post-rows N] [--seed N]
        [--facts-per-part N] [--json PATH]

Matching runs on every row. Recording facts and closing the window run against DynamoDB Local on
`--post-rows` rows. With `--facts-per-part`, a window is closed in parts that are posted one after
another, and the times of the close and of the slowest part are reported. The exit status is 1 if
any check fails.
"""
