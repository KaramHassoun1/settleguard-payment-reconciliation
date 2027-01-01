"""Check a deployed environment with a generated window, or list what is left after deleting one.

    python -m entrypoints.aws_check run [--rows N] [--seed N] [--env NAME]
        [--timeout-minutes N] [--json PATH]
    python -m entrypoints.aws_check leftovers [--env NAME]

This calls AWS, with the credentials and the Region of the shell. `run` uploads files to the inbox,
waits until every part of the window is posted, sends late payouts for some of the payments that
wait, and compares the ledger with the expected one. `leftovers` only reads. The exit status is 0 if
the check passed or nothing is left, 1 if it failed or something is left, and 2 if it could not run
or could not see how the run ended.

Use one `run` at a time on an environment, because the write units are counted for the whole table.
"""
