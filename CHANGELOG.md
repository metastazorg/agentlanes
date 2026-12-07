# Changelog

## 0.4.2 (2026-12-07)

- The Claude Code marketplace is now named `stazlabs`: install with `/plugin install agentlanes@stazlabs`. If you added the old marketplace, remove it and add `stazlabs/agentlanes` again. No code changes.

## 0.4.1 (2026-12-06)

- Package links point to the new home, github.com/stazlabs/agentlanes. Author is now Staz Labs. No code changes.

## 0.4.0 (2026-12-06)

Several agents in one file (same-file mode, from the `same-file` branch):
- Several agents in one file: a claim path may be `file::symbol` (Python functions/classes/methods via `ast`; a
  definition-line + brace/indent heuristic for other languages) or `file#L40-90`. Region claims on one file conflict only
  where their lines overlap; region vs a whole-file claim still conflicts. Works in `claim`, `who`, `list`, the MCP tools
  and the board.
- The Claude Code hook maps each Edit/Write/MultiEdit to the lines it changes and refuses only edits to another agent's
  lines (a stale `Write` that would drop another agent's change is refused too); NotebookEdit, Codex and Cursor edits to a
  shared file are refused with a reason. A short per-file write lease serialises tool calls on a shared file.
- New PostToolUse hook (same command; `init --claude-code` adds it, `doctor` warns if missing): ends the write lease,
  re-anchors regions, grows a line region over what its holder appended, reports `region.clobbered`.
- `edit` events carry line numbers; `blame` prints them.
- `run`: a region claim makes its whole file writable (Landlock is per file) and says so.
- `init --claude-code` writes a 15 s PreToolUse timeout (the hook may wait up to `$AGENTLANES_EDIT_WAIT`, 8 s).
- Design, measurements and the recorded three-agent run: `docs/DESIGN-same-file.md`, `docs/same-file-report.md`,
  `examples/same-file-three-agents/`.

Also new:
- `agentlanes why PATH` (and MCP tool `why`): why an edit of PATH is refused, in one answer: every claim covering it
  (file, directory or region), the holder and description, how the claim ends (lease process / TTL), the holder's usual
  hold time from its past releases and so when PATH should be free, the latest refusals on PATH, handoff notes, and the
  exact next command. `--json`; exit 1 when another agent holds it. The hook's refusal now names the `events wait`
  command for that claim and points to `why`.
- Handoff notes: `release TOPIC --note TEXT` (MCP `release` with `note`) leaves a note on the claim's paths; the next
  agent that claims an overlapping path or asks `who`/`why` sees it. A newer note on the same paths replaces it; notes
  expire after `$AGENTLANES_NOTE_DAYS` (7). `agentlanes notes [PATH]` lists them; the note is also in `claim.done`.

Faster (`tools/bench.py`, new; median of 15 runs on Linux x86_64, before = 0.3.5 + same-file):
- hook 184 -> 106 ms, same-file hook pre+post 393 -> 272 ms, slot handoff to the next waiter 188 -> 26 ms,
  `events tail` 564 -> 130 ms, `status` 666 -> 229 ms, `blame` 1144 -> 262 ms (40 000-event log).
- The hook no longer imports argparse, subprocess, threading, ast, difflib or hashlib unless it needs them, and reads
  the claims once per call. Event readers go backwards from the end and stop early (`events tail`, `status`, the board,
  `events stats --since`). Lease liveness is one `/proc` read (Linux) or one `ps` (macOS) and is checked once per pid
  per pass; Linux lists processes from `/proc` instead of running `ps`. Slot polls that change nothing no longer
  rewrite and fsync the queue, and the head of the queue polls every 30 ms. Short-lived files (slot queue, holder
  records, write leases) are not fsynced; claims and jobs still are.

Fixed / rough edges:
- A write lease whose holder process died is free at once (was: other agents waited up to 5 s).
- A claim record without owner or times (hand-edited, truncated) no longer crashes every command; it still protects
  its paths, as held by `?`. Garbage in a slot queue file is ignored.
- `release` says who holds a topic you do not hold, and that no claim of that name exists when none does.
- `jobs done abc` says the id must be a number (was a traceback); an unusable state directory names the setting to
  change; a slot command that cannot start logs `slot.release rc=127`.
- Tests: the board's HTTP test skips where TCP to 127.0.0.1 is blocked (a socket-free test of the board's data runs
  everywhere); on Landlock ABI 1 a cross-directory link refused with EXDEV counts as denied.

## 0.3.5 (2026-11-26)
- `board`: the URL line is flushed at once, so `agentlanes board > board.log &` shows where the page is (it was held in the pipe buffer).
- `init` / `doctor`: when `agentlanes` is not on PATH, the fix names the real place (activate this virtualenv, add its bin/ to PATH, or `pipx install agentlanes-cli`) instead of a checkout-only `pip install .`; `init` also says the hook already works through the full path.

## 0.3.4 (2026-11-25)
- MCP: `renew` tool; claims made through MCP default to a 480 min safety cap (the lease still ends when the agent exits), so a long session no longer loses its claim silently after 2 h.
- `claim --path P` (repeatable) next to `--paths a,b`; the MCP server now passes each path separately, so a file or directory name containing a comma is no longer split into two paths.

## 0.3.3 (2026-11-25)
- MCP server: arguments are checked against each tool's schema (type, required, enum, unknown keys) and a malformed request can no longer crash the server; fuzz test with 120 random requests.
- `who` logs a `claim.wait` event when it finds a path held (who waited for whom shows up in events, board and blame).
- Example: two real Claude Code agents coordinating through the MCP server (`examples/mcp-two-agents/`), including a lease reaped when an agent exits without releasing.

## 0.3.2 (2026-11-25)
- `agentlanes board` shows lanes (holder, branch, unsaved changes).
- PyPI: clearer description and search keywords.

## 0.3.1 (2026-11-25)
- `agentlanes doctor` starts the project MCP server and checks it answers `initialize`.
- `agentlanes init --mcp`: registers the MCP server in the project's `.mcp.json` (merged with other servers, old file backed up, idempotent), so everyone who clones the repo gets the tools.

## 0.3.0 (2026-11-24)
- `agentlanes board`: read-only live web page (localhost) of agents, claims, slots, jobs and events.
- `agentlanes lane new|list|done`: one git worktree per agent on branch `lane/NAME`, claimed so other agents are kept out; `done` refuses to drop unsaved work and keeps the branch. MCP tool `lane`.

## 0.2.0 (2026-11-24)
- `agentlanes mcp`: MCP server on stdio (standard library only). Tools: claim, release, who, list_claims, status, jobs, events, blame.
- Claude Code plugin (`plugin/`) and marketplace (`.claude-plugin/marketplace.json`): MCP tools + edit hook + skill.
- `agentlanes blame PATH`: the editor hook now records allowed edits (`edit` events) next to refusals; `blame` lists who edited what.
- `who` logs a `claim.wait` event when it finds a path held (who waited for whom shows up in events, board and blame).
- Example: two real Claude Code agents coordinating on one file (`examples/two-agents/real-session.txt`).
- `agentlanes status --watch [SEC]`: live view that redraws until Ctrl-C.

## 0.1.1 (2026-11-24)
- CI on every push: unit tests, `agentlanes doctor` and `demo.sh` on Linux (Python 3.9–3.12) and macOS (3.10, 3.12).
- macOS: first real runs; a platform-dependent test fixed.
- README: test badge, macOS status, absolute links so they also work on PyPI.
- Packaging: the PyPI name is `agentlanes-cli` (`agentlanes` was too close to an existing project); command and import stay `agentlanes`.

## 0.1.0 (2026-11-23)
- First release: claims with path leases (released when the holder process dies), N-slot job queues with memory caps,
  an append-only event log, a job queue, `status`, `init`, `doctor`.
- Hooks: Claude Code (tested in a real session), Codex, Cursor (experimental).
- `agentlanes run`: kernel-enforced write lanes on Linux via Landlock (tested in a real Claude Code session).
