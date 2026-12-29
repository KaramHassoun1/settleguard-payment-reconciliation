"""Check a deployed stack with a generated window, or list what is left after deleting one.

    python -m entrypoints.aws_check run [--rows N] [--seed N] [--stack NAME]
        [--timeout-minutes N] [--json PATH]
    python -m entrypoints.aws_check leftovers [--stack NAME]

This calls AWS, with the credentials and the Region of the environment. `run` uploads files to the
stack, waits until every part of the window is posted, and compares the ledger with the expected
one. `leftovers` only reads. The exit status is 0 if the check passed or nothing is left, 1 if it
failed or something is left, and 2 if it could not run or could not see how the run ended.

Use one `run` at a time on a stack, because the write units are counted for the whole table.
"""
