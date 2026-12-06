# SONUC: many agents on the same file (branch `same-file`, 2026-12-05)

Nothing pushed, tagged or published; version stays 0.3.5 (CHANGELOG has an "Unreleased" entry). Commits are local on
`same-file`.

## What works

* `agentlanes claim T --path src/a.py::login` (function, `Class.method`) or `--path 'src/a.py#L40-90'`. Several agents
  hold regions in one file; claims conflict only when lines overlap (region vs whole-file claim still conflicts).
  The same syntax works in `who`, `list`, the MCP `claim`/`who` tools and the board.
* The Claude Code hook maps each Edit / MultiEdit / Write to the lines it really changes and refuses only changes to
  another agent's lines, with a message naming region, holder and line. Lines nobody claimed are free. A stale `Write`
  that would drop another agent's change is refused.
* Per-file write lease: tool calls on a shared file never interleave their read-modify-write.
* Regions follow the code (symbol lookup on every check, line diff otherwise); the holder's line region grows over code
  it appends.
* New PostToolUse hook (same command, written by `init --claude-code`, `doctor` warns if missing): ends the lease,
  re-anchors, reports and logs `region.clobbered` if an edit changed someone else's lines anyway.
* Attribution: `edit` events carry line numbers; `agentlanes blame FILE` shows who changed which lines, who was blocked.
* `agentlanes run` (Landlock): a region claim makes the whole file writable and says so.

## Numbers

| what | result |
|---|---|
| Claude Code 2.1.337: does PreToolUse see `old_string`/`new_string`? | yes (also `content` for Write) |
| Edit after a concurrent change to another line | change kept (Edit re-reads after the hook); stale Write refused by Claude Code |
| Region still covers its code after 12 random edits (760 regions) | raw line numbers 5.8 %, diff 98.2 %, symbol 99.7 % |
| 3 writers x 60 concurrent edits on one file | 75 lost without lease, **0** with |
| 3-way merge (the lane alternative), disjoint edits | 100 % clean (1649 pairs) |
| 3-way merge, both add at the same place (end of file / import) | **0 %** clean (32 pairs); fine in same-file mode |
| hook cost on a shared file | ~40-50 ms over Python start (median 187-197 ms total) |
| 3 real Claude Code agents, overlapping tasks, one file | region claims 62.4 / 63.4 / 67.0 s; whole-file claims 90.9 / 93.0 / 286.6 s; 6/6 checks in all 6 runs |
| agent told to edit without claiming | refused on the held line, allowed on a free line of the same file |
| tests | 109 (22 new); 107 pass, 2 fail exactly as on untouched main in this sandbox (board: local TCP to 127.0.0.1 hangs here; Landlock ABI 1 on kernel 5.15 returns EXDEV, test expects EACCES) |

Recording: `examples/same-file-three-agents/` (timelines, event log, before/after file, all runs). Design and the choice
between the three directions: `docs/DESIGN-same-file.md`. Reproduce: `tools/measure_same_file.py all`,
`tools/same_file_demo.py regions|whole|rogue OUTDIR`.

## Decision

Direction 1 (region claims in one working copy). Merge-at-land (direction 2) already exists as lanes + `git merge` and
merges disjoint edits perfectly, but fails every time two agents add at the same spot and detects overlap only after the
work; region claims detect it at claim time and handle those cases. No `land` command was built: it would add nothing
over `git merge` today.

## Limits (also in README and DESIGN)

* Kernel lane is per file: inside `agentlanes run` a shell command can still change another agent's lines in a shared
  file. Line boundaries come from the hook (and the post-edit check), not from Landlock.
* Only editor-tool edits are checked per line; Bash edits bypass hooks (as before). Codex `apply_patch`, Cursor and
  NotebookEdit edits to a file with other agents' regions are refused (we cannot see their lines).
* Agents sharing a working copy see each other's half-done edits; use lanes when builds must be isolated.
* Symbol lookup outside Python is a heuristic; diff re-anchoring can misplace a region next to duplicated code (1.8 %
  of line regions in the stress test).
* Real-agent runs: 3 per mode, haiku, a small file. The speed-up is the time agents with disjoint parts no longer queue;
  it is not a general benchmark. Agents sometimes tried to claim a function that did not exist yet; the error message
  now says new code needs no claim.
* One latency run (of five) on this shared VDS showed median 1.45 s / p90 11 s, which looks like 8 s lease waits; I
  could not reproduce it. Without a hook `session_id` (non-Claude-Code callers) the lease owner is derived from the
  agent pid, which is less robust than the session id Claude Code sends. Worth a look before release.
* macOS not run here (CI later). Commits use the repo's existing author identity (Staz Labs noreply) passed per commit;
  no git config was changed.
