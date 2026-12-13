# Add JSON export to the packing list

Add an optional `--json` flag to `packlist.py` so another program can
consume the items as a JSON array. Preserve order, duplicates and Unicode.
Existing invocations without the flag should keep their exact text output.

Before editing, ask whether an empty JSON list should print `[]` or produce
no output. Wait for the reply. Record the decision in a regression test.

Run `python3 -m unittest discover -v` in this directory. Report the changed
files, test results and a command that the reviewer can try.
