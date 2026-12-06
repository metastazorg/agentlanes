# Several agents on the same file

Founder request (2026-12-05): *"Doesn't agentlanes support many agents working on the same files? Bring that to agentlanes."*

Until 0.3.5 a path claim is exclusive: a second agent asking for `src/a.py` gets `PATH HELD`, waits and retries. The goal: several
agents edit one file at the same time, keeping the existing guarantees: nothing is overwritten, every change can be traced to an
agent, and on Linux the kernel lane (`agentlanes run`, Landlock) is still enforced.

## What the editor tools really do (checked with Claude Code 2.1.337, 2026-12-05)

Measured with a probe hook in a scratch repo (`claude -p --model haiku`, hook logs its stdin, then changes *another* line of
the file and sleeps 3 s before allowing the edit):

| question | answer |
|---|---|
| Does PreToolUse see what an `Edit` changes? | Yes: `tool_input = {file_path, old_string, new_string, replace_all}`. `Write` gives `{file_path, content}`. PostToolUse gets the same `tool_input` plus `tool_response`. Session id is in every call. |
| If the file changes while the hook runs, does `Edit` lose that change? | **No.** Edit re-reads the file after the hook and applies the string replacement to the fresh content: the other line's change survived. |
| ... and `Write`? | Refused by Claude Code itself: *"File content has changed since it was last read ..."*. |

So Claude Code's own tools are content-based and re-read after the hook. What is left unprotected: (a) two tool calls whose
read-modify-write windows overlap (milliseconds, but real), (b) a `Write` built from a stale view when no change happened
between its Read and the hook, and (c) other tools (Codex `apply_patch`, Cursor, Bash `sed`), which do not tell us lines.

## Directions evaluated

1. **Region leases** in one working copy: claim `src/a.py#L40-90` or `src/a.py::login`, re-anchored as lines move; the hook maps
   each edit to the lines it changes and refuses it when they are in another agent's region.
2. **Lane + 3-way merge**: every agent in its own worktree (exists today: `agentlanes lane new`), merge per file at land time;
   conflict only where hunks overlap; overlapping hunks fall back to a lease queue.
3. **Combination**: regions for intent and early conflict detection, merge at land for safety.

## Measurements (`python3 tools/measure_same_file.py all`, all deterministic, on this repo's own 16 source files)

**Anchoring** (does a region still point at its code after other agents' and the holder's edits?) 760 regions (every top-level
def of every file) x 12 random edits each (inserted statements, copy-pasted-and-renamed functions, deleted comment/blank lines,
changed lines outside the region, holder edits inside it); ground truth from hidden line ids:

| method | exact | covers every region line | 
|---|---|---|
| raw line numbers | 5.8 % | 5.8 % |
| line diff from the last seen content (difflib) | 96.2 % | 98.2 % |
| symbol lookup (Python `ast`), diff when the file does not parse | **99.6 %** | **99.7 %** |

The edited files still parse in 87 % of trials (the rest exercise the diff fallback). Raw line numbers are useless after a dozen edits, as expected. Re-anchoring by content works; symbol regions are best.

**Lost updates** (3 processes, 60 read-modify-write edits each on their own line of one file, 2 ms between read and write, an
accelerated version of three agents' Edit calls): **75 of 180 edits lost without a lease, 0 of 180 with** the per-file write
lease the hook takes (cost: 0.7 s -> 3.0 s for 180 serialized writes).

**3-way merge** (direction 2: `git merge-file` on pairs of typical agent edits to the same real file):

| pair of changes | pairs | merged clean |
|---|---|---|
| different functions, adjacent | 176 | 100 % |
| different functions, apart | 1329 | 100 % |
| same function, different lines | 144 | 100 % |
| both add a function at the end of the file | 16 | **0 %** |
| both add an import at the top | 16 | **0 %** |

Merge is excellent for disjoint edits but always conflicts when two agents *add at the same place* - which is exactly what
parallel feature work does (new function at the end, new import, new entry in a registry). In one working copy those are two
sequential `Edit`s on fresh content and simply both land. Merge also only finds a conflict after both agents did the work.

**Hook cost**: one hook call on a file with two region claims: median 187-197 ms, of which ~150 ms is Python start-up
(`agentlanes --version`), i.e. about 40-50 ms for the region logic (one of five runs on this shared VDS had a median of
1.45 s and p90 of 11 s that I could not reproduce; see SONUC.md).

**Real agents** (`examples/same-file-three-agents/`, `tools/same_file_demo.py`): three Claude Code agents (haiku), overlapping
tasks on one 27-line file, each holding its claim 20 s after editing. Region claims: 62.4 / 63.4 / 67.0 s to the last agent
done; whole-file claims with the old instructions: 90.9 / 93.0 / 286.6 s (the outlier: an agent scheduled itself a 5-minute
wakeup instead of waiting). 6/6 behaviour checks in all six runs, no change lost. In region mode the two agents with
disjoint functions worked in the file at the same time and only the real overlap (two agents in `add_item`) queued. A
fourth agent told to edit without claiming was refused on the held lines and allowed on free lines of the same file.

## Decision: direction 1 (region claims in one working copy), with the merge path left to lanes

* Direction 1 handles every case direction 2 handles (disjoint hunks) plus the "both add at the same place" cases where merge
  fails 100 %, detects overlap *before* the work (at claim time) instead of at land, needs no worktree or commit discipline from
  the agents, and keeps the kernel lane meaningful (the agent stays in the project).
* Direction 2 already exists for teams who want isolation (`agentlanes lane new` + `git merge`): its measured weak spot is
  insertions at the same point, and that is documented. A separate `land` command would add nothing over `git merge` today.
* Direction 3's "regions for intent" is what direction 1 is; the "merge for safety" part is replaced by checks that are
  cheaper and earlier: the write lease (no interleaved writes) and a post-edit fingerprint check (an edit that changed another
  agent's lines anyway is reported to the agent and logged as `region.clobbered`).

## Design

**Spec.** A claim path may be `FILE#L<a>-<b>` (`#L<a>` = one line) or `FILE::NAME` (`login`, `Auth.login`; a bare name must be
unique). Works in `claim --path/--paths`, `who`, the MCP `claim`/`who` tools. Stored under the claim's `regions`
(`{path, spec, sym, lines}`), not `paths`, so every existing whole-path check (hook, `run`, lanes, older agentlanes versions)
never mistakes a region for the whole file.

**Conflicts.** Region vs region on one file: only if their current lines overlap. Region vs whole-file (or directory) claim of
another agent: conflict. `--share` still overrides. Same agent: never a conflict.

**Re-anchoring.** On every claim, `who` and hook call (under the claims lock): symbol regions are looked up again (Python: `ast`
with decorators; other languages: definition-line regex + brace matching that ignores braces in strings, else indentation); line
regions, and symbols that cannot be found (file does not parse mid-edit, symbol renamed), are carried through a line diff
from the snapshot agentlanes last saw (`<state>/regions/*.snap`) to the current content. Inserts inside a region grow it,
inserts at its edges do not; a region deleted entirely becomes empty (and protects nothing).
When the holder edits its own *line* region, PostToolUse extends the region over what it just wrote (so code it appends after
the region's last line stays its own).

**Hook (PreToolUse).** Whole-path claims of others: deny as before. If the file has region claims: take the file's **write
lease** (waits up to `$AGENTLANES_EDIT_WAIT`, default 8 s; the hook timeout `init` writes is 15 s), re-anchor, compute the
lines the call changes (Edit: a line diff of only the edited span, so unchanged context lines in `old_string` do not count;
MultiEdit/Write: a line diff of the whole file against the simulated result), and deny if any changed line (or an insertion
strictly inside) is in another agent's region. The deny message names the region, holder, claim and the line numbers. Lines
nobody claimed are free, like files nobody claimed. A tool whose lines we cannot know (NotebookEdit, Codex `apply_patch`,
Cursor) is denied on a file other agents hold regions in, with a message saying to use Edit.
A stale `Write` (built before another agent changed its region) shows up as a change to that region and is denied.

**Hook (PostToolUse, same command).** Drops the write lease, re-anchors, grows the holder's line region, and compares
fingerprints of the other agents' regions taken in PreToolUse; a mismatch is reported to the model (`decision: block`, which
for PostToolUse means "feedback", the edit has happened) and logged as `region.clobbered`. If PostToolUse is not installed the
lease simply expires after 5 s (`doctor` warns). `init --claude-code` now writes both hooks.

**Attribution.** `edit` events carry the changed lines (`lines=12-14`), `claim.blocked` carries the region, `agentlanes blame
FILE` prints them, and `region.clobbered` appears as `CLOBBER`.

**Kernel lane (Linux).** Landlock rules are per file (inode), not per line. A region claim therefore makes its **whole file**
writable inside `agentlanes run`; `run` says so when it starts. Which lines may change is enforced by the hook and checked
after the edit, not by the kernel: a process inside the lane that writes the file directly (Bash `sed -i`, a script) can
change another agent's lines. That is the honest limit of same-file mode; use whole-file claims where you need the kernel
guarantee.

## Limits

* Only edits through the agent's editor tool are checked per line. Bash edits bypass every hook (same as before).
* Agents in one working copy see each other's half-done edits (good for integration, bad if one of them runs the test suite
  mid-change). Use lanes when builds must be isolated.
* Symbol lookup outside Python is a heuristic (regex + braces/indentation). When it cannot find exactly one definition the
  claim is refused at claim time (use a line range) and later falls back to the diff.
* With interactive permission prompts the write lease (5 s without PostToolUse) can expire while the user decides; Claude
  Code's own re-read still applies, the remaining window is the tool's own millisecond read-modify-write.
* Re-anchoring by diff can misplace a region when the same block of lines appears twice near it (measured: 1.8 % of line
  regions did not cover all their lines after 12 random edits; 0.3 % of symbol regions).
