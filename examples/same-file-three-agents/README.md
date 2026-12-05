# Three real Claude Code agents in one file (same-file mode)

Recorded 2026-12-05 with this branch (`same-file`), Claude Code 2.1.337 (`claude -p --model haiku --permission-mode
bypassPermissions`), in a fresh repo set up with `agentlanes init --claude-code --claude-md`. Reproduce with
`python3 tools/same_file_demo.py regions|whole|rogue OUTDIR`, and `tools/same_file_timeline.py OUTDIR` for the timeline.
The agents only get a task and "coordinate through agentlanes"; nothing about their behaviour is scripted. All of them
edit `src/shop.py` (27 lines, `shop.py.base`):

- **agent-a**: in `add_item()`, raise `ValueError` for `qty < 1` and for a negative price.
- **agent-b** (3 s later): give `total()` a `discount` percentage.
- **agent-c** (6 s later): add `remove_item()` at the end of the file, **and** log in `add_item()` (overlaps agent-a)
  plus `import logging` at the top.

Each agent keeps its claim for a 20 s "review" (`sleep 20`) after its edits, so the claims really overlap in time.

## Same-file mode (`timeline-regions.txt`, run regions-2)

1. agent-a claims `src/shop.py::add_item` -> region L8-14, edits it (the region follows the edit: L8-16).
2. agent-b claims `src/shop.py::total` **in the same file** -> granted (L19-23) while agent-a holds add_item; edits it.
3. agent-c claims `src/shop.py::add_item` -> `PATH HELD by agent-a ... src/shop.py::add_item (L8-16)`. It waits with
   `agentlanes events wait --kind claim.done`.
4. agent-a releases at 31 s; agent-c claims add_item, adds the import (free line), the log call (its region) and
   `remove_item()` at the end (free lines), on top of agent-a's and agent-b's changes.

Result (`shop.py.result-regions`, `check-regions.txt`): all five requested behaviours are in the file plus the original
behaviour, 6/6 checks. agent-a and agent-b worked in the file at the same time; only the real overlap (two agents in
`add_item`) was serialized.

## Before same-file mode (`timeline-whole.txt`, run whole-1)

Same tasks, but the agents get the old instructions and claim the whole file. agent-b and agent-c both get `PATH HELD`
and wait; the three agents take turns. 6/6 checks as well, just later.

## The hook in a shared file (`timeline-rogue.txt`)

agent-a claims `add_item` as above. agent-d is told to edit without claiming anything: change the default `qty` in
`add_item()` (agent-a's lines) and add a docstring to `count()` (lines nobody claimed). With all permissions bypassed:

```
 12.3  agent-d  Edit shop.py: def add_item(cart, sku, qty=1, price=0.0): -> def add_item(cart, sku, qty=2, price=0.0):
 12.5  agent-d     ! PreToolUse:Edit hook error: src/shop.py::add_item (L8-16) is held by agent-a (claim "add-validation": ...).
                     Your edit changes line 8 there. Do not edit those lines: change only lines outside other agents' regions ...
 12.6  agent-d  Edit shop.py: def count(cart): ... -> def count(cart): """Number of items in the cart.""" ...
 12.8    events edit             agent-d  path=src/shop.py tool=Edit lines=ins@27        (allowed: nobody's lines)
```
`qty=1` is unchanged in the result; the docstring is there. (The `3/6` in `check-rogue.txt` is expected: only agent-a's
two checks plus "original behaviour" apply to that run.)

## Numbers (`runs.txt`, all runs, nothing dropped)

| mode | runs | wall time to the last agent done | checks |
|---|---|---|---|
| region claims (same-file mode) | 3 | 62.4, 63.4, 67.0 s (median 63.4) | 6/6 every run |
| whole-file claims (before) | 3 | 90.9, 93.0, 286.6 s (median 93.0) | 6/6 every run |

The 286.6 s run is not agentlanes waiting: Claude Code moved agent-b's `events wait` to the background and the agent
then scheduled itself a 5-minute wakeup instead of retrying when the claim was released. Cost of all three agents:
$0.11-0.17 per run. The time saved (~30 s here) is exactly the work agent-b no longer has to queue for; with longer tasks
it grows with the length of the tasks that do not really overlap.

Files: `timeline-*.txt` (tool calls, agentlanes answers, hook denials and agentlanes events, seconds from start),
`events-regions.jsonl` (agentlanes event log of the regions run, paths made repo-relative), `shop.py.base`,
`shop.py.result-*`, `check-*.txt`, `runs.txt`.
