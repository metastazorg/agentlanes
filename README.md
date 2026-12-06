# agentlanes

<p align="center"><img src="https://raw.githubusercontent.com/stazlabs/agentlanes/main/docs/demo.svg" width="800" alt="agentlanes demo: three agents share one file and one build slot, then a real Claude Code session is stopped by Landlock"></p>

<sub>A recorded run of <code>./demo.sh</code> (real timing), then a replay of a <a href="https://github.com/stazlabs/agentlanes/blob/main/examples/landlock/real-session.txt">real Claude Code session</a> under <code>agentlanes run</code>. Regenerate with <code>tools/make_demo_svg.py</code>; video: <a href="https://github.com/stazlabs/agentlanes/blob/main/docs/demo.mp4">docs/demo.mp4</a>.</sub>

[![test](https://github.com/stazlabs/agentlanes/actions/workflows/test.yml/badge.svg)](https://github.com/stazlabs/agentlanes/actions/workflows/test.yml) [![PyPI](https://img.shields.io/pypi/v/agentlanes-cli)](https://pypi.org/project/agentlanes-cli/)

Coordination for several AI coding agents (Claude Code, Codex, Cursor, Aider, ...) working on one Linux or macOS machine.

```sh
pip install agentlanes-cli                                   # CLI + MCP server, Python 3.9+, no dependencies
# in Claude Code:
/plugin marketplace add stazlabs/agentlanes
/plugin install agentlanes@stazlabs                          # MCP tools + edit hook + skill
```

## The problem

- Two agents edit the same file at the same time and one silently overwrites the other.
- Two agents start a full build or test suite at once and the machine runs out of memory.
- Nobody, human or agent, can see who is working on what, or tell when another agent has finished.

agentlanes gives agents four small primitives for this: **claims** (leases on topics and paths), **slots** (an N-slot queue
for heavy commands), an **event log** that agents can block on, and a **job queue**. It is one Python package,
standard library only, no daemon. State is a directory of JSON files guarded by `flock`.

## 60-second quickstart

```sh
pip install agentlanes-cli            # Python >= 3.9, no dependencies; the command is `agentlanes`
cd your-project
agentlanes init --claude-code --agents-md
agentlanes doctor                     # every line should say ok/info; anything else comes with a fix
```

On a fresh Ubuntu or Debian machine `pip` is not installed, and from Ubuntu 23.04 / Debian 12 a plain `pip install`
outside a virtualenv is refused (`externally-managed-environment`). Use pipx there:

```sh
sudo apt install pipx && pipx ensurepath     # then open a new shell so ~/.local/bin is on PATH
pipx install agentlanes-cli
```

Or install into a project virtualenv (`python3 -m venv .venv` needs `sudo apt install python3-venv` on Ubuntu/Debian).
Either way, the agents must see `agentlanes` on their `PATH`; `agentlanes doctor` checks that.

`init` is safe to run again. It creates `.agentlanes/` (this project's state, git-ignored by a `.gitignore` inside it),
merges a `PreToolUse` hook into `.claude/settings.json` without touching your other settings or hooks (the previous file
is kept as `settings.json.agentlanes-backup-<time>`), and appends the agent instructions to `AGENTS.md` once, between
`<!-- agentlanes:begin/end -->` markers. Other targets: `--claude-md`, `--cursor` (`.cursor/rules/agentlanes.mdc`),
`--strict` (see [Fail-open or fail-closed](#fail-open-or-fail-closed)).

From then on your agents (and you) work like this:

```sh
agentlanes claim login-page --paths src/login.py --pid self --desc "add OAuth button"
agentlanes who src/login.py           # -> HELD by claude-4242 (login-page, since 14:02:11) ...
agentlanes slot heavy 1 -- make -j8   # waits its turn if another agent is already building
agentlanes release login-page
agentlanes status                     # agents, claims, slots, jobs, recent events on one screen
```

`--pid self` ties the claim to the coding agent the command runs under, so it only works from inside an agent (Claude
Code, Codex, ...). From your own terminal leave it out (the claim then ends on `release` or after its TTL) or pass
`--pid PID`.

In Claude Code the hook refuses an edit to a path another agent has claimed, even if the agent forgot to check
([a real session](https://github.com/stazlabs/agentlanes/blob/main/examples/claude-code/real-session.txt)). Two real Claude Code agents sharing one file: agent B saw `PATH HELD`, waited for agent A to release, then made its edit; both edits survived ([transcript](https://github.com/stazlabs/agentlanes/blob/main/examples/two-agents/real-session.txt)). To see three agents compete for one file and
one build slot, run the demo from a clone (it needs only `python3` and `bash`, no install; transcript:
[demo-output.txt](https://github.com/stazlabs/agentlanes/blob/main/demo-output.txt)); on Linux with Landlock it ends with a kernel-lane step:

```sh
git clone https://github.com/stazlabs/agentlanes && cd agentlanes && ./demo.sh
```

On Linux, start an agent under `agentlanes run` and the kernel itself refuses writes outside its claimed paths, including
writes made through shell commands that no hook sees ([a real Claude Code session](https://github.com/stazlabs/agentlanes/blob/main/examples/landlock/real-session.txt)):

```sh
agentlanes claim login-page --paths src/auth/ --desc "add OAuth button"
agentlanes run --allow-tmp --allow-common -- claude      # writes only in src/auth/, its temp dir, its own config
```

## Commands

### Claims

| Command | What it does |
|---|---|
| `claim TOPIC [--paths a,b] [--pid self\|PID] [--desc T] [--ttl MIN] [--share]` | Take a named claim. Fails (exit 1) if another agent holds `TOPIC` or any overlapping path. A directory claim covers everything under it. A path may be part of a file, `file::symbol` or `file#L40-90`: see [Several agents in one file](#several-agents-in-one-file). `--share` allows overlap on purpose. |
| `release TOPIC [--note TEXT]` | Drop your claim. `--note` leaves a [handoff note](#handoff-notes) for the next agent on these paths. `--force` drops someone else's. |
| `renew TOPIC [--ttl MIN]` | Extend your claim. |
| `who PATH...` | Which claim covers these paths (exit 1 if any). `PATH` may be `file::symbol` or `file#L10-20`. |
| `why PATH... [--json]` | Why an edit of PATH is refused: who holds it, how the claim ends, when it should be free, recent refusals, notes, the next command. See [below](#why-was-my-edit-refused). |
| `notes [PATH] [--json]` | Handoff notes left on paths. |
| `check TOPIC` / `list [--json]` / `reap` | Is a topic held; list live claims; drop dead and expired ones now. |

Every claim expires after `--ttl` minutes (default 120). With `--pid`, the claim is a **lease**: it ends as soon as that
process exits, including on `kill -9` or an OOM kill. `--pid self` means the coding-agent process this command runs
under (found by walking up the process tree to a known agent executable: `claude`, `codex`, `cursor-agent`, `aider`,
`gemini`, ...; add names with `AGENTLANES_AGENT_NAMES=a,b`). A recycled pid is detected by process start time.

Who you are (`--by`) defaults to `$AGENTLANES_AGENT`, else `<agent>-<pid>` of the enclosing agent, else `$USER`.

### Several agents in one file

A claim path can name part of a file. Two such claims on one file conflict only if their lines overlap, so agents can
work in the same file at the same time:

```sh
agentlanes claim login  --path src/auth.py::login   --pid self   # a function (Python: ast; also Class.method)
agentlanes claim logout --path src/auth.py::Auth.logout --pid self   # another agent, same file: fine
agentlanes claim tail   --path 'src/auth.py#L120-140' --pid self  # or a line range
agentlanes who src/auth.py                                         # lists the regions held in it
```

The edit hook maps every Edit/Write/MultiEdit to the lines it changes and refuses it only when one of them is in
another agent's region ("src/auth.py::login (L4-7) is held by agent-a ... Your edit changes line 6 there"). Lines nobody
claimed are free (a new import, a new function at the end). Regions follow their code: symbols are looked up again on
every check, line ranges are carried through a diff when lines above them move. While an edit runs the agent holds a
short write lease on the file, so two agents' tool calls never interleave their read-modify-write, and the PostToolUse
hook (written by `init --claude-code`) reports an edit that changed another agent's lines anyway. `blame FILE` shows
who changed which lines. Under `agentlanes run` a region claim makes the whole file writable: Landlock works per file,
so in a shared file the line boundaries come from the hook, not the kernel. Codex and Cursor edits to a file
someone else holds regions in are refused (their hooks do not tell us lines). Design, measurements and limits:
[docs/DESIGN-same-file.md](docs/DESIGN-same-file.md); a recorded run with three real agents: [examples/same-file-three-agents/](examples/same-file-three-agents/).

### Why was my edit refused?

`agentlanes why PATH` puts together what is otherwise spread over `who`, `list`, `events` and `blame`, for the agent
that was just refused (or a human wondering why nothing moves):

```
$ agentlanes why src/shop.py
BLOCKED: /work/src/shop.py is held by claude-4242

  claim "cart-totals" by claude-4242: add tax to cart totals
    covers:  region /work/src/shop.py::add_item (L12-30)
    held:    since 14:02:11 (6m)
    ends:    when process 4242 exits (it is running), or at 22:02:11 at the latest (TTL, 7h53 left)
    usually: claude-4242 keeps a claim 9m (median of 5 releases in 7 days); expected free around 14:11:20
  14:07:40  codex-5150 was refused: Edit of lines 18-19 (held by claude-4242, claim "cart-totals")
  handoff note from claude-3131 (claim "cart", 1h04 ago): totals are cents (int), never floats

next:
  wait for it:     agentlanes events wait --kind claim.done --topic cart-totals --timeout 900
  or work beside:  lines outside the held regions are free; claim yours with /work/src/shop.py#L<a>-<b> or /work/src/shop.py::NAME
  humans only:     agentlanes release cart-totals --force
```

It covers whole-file, directory and region claims (`why src/shop.py::checkout` answers for that function only), uses
the hook's own idea of "mine" (so `why` and the hook never disagree), exits 1 when another agent holds the path, and
has `--json`. The "usually" line is the median `held_s` of the holder's `claim.done` events. The hook's refusal
message now ends with the `events wait` command for that claim and points to `why`. MCP tool: `why`.

### Handoff notes

An agent that stops in the middle of something can leave a note on the paths it held:

```sh
agentlanes release cart-totals --note "tax done; rounding test in test_cart.py still fails, see TODO in add_item"
```

The next agent that claims an overlapping path (or a region of the same file), or asks `who` or `why` about it, gets
the note with who left it and when: `handoff note from claude-4242 (claim "cart-totals", 3m ago): ...`. Notes are not
messages to one agent; they stay on the paths until a newer note on the same paths replaces them or they are older
than `$AGENTLANES_NOTE_DAYS` (default 7). `agentlanes notes [PATH]` lists them, and the note is also kept in the
`claim.done` event. Through MCP: `release` with `note`.

### Lanes: one worktree per agent

```sh
agentlanes lane new auth --desc "OAuth button"   # .agentlanes/lanes/auth on branch lane/auth, claimed for you
cd .agentlanes/lanes/auth && claude                # this agent works here; others are refused by the hook
agentlanes lane list                              # name, branch, holder, unsaved changes
agentlanes lane done auth                         # removes the worktree (refuses if work is unsaved), keeps the branch
```

Two agents in two lanes never share working files, so neither can overwrite the other; merging the branches is the
normal git review step. The lane sits inside the project's `.agentlanes/` (ignored by git), so agents in a lane still
share the project's claims, slots, jobs and events. Also available as the MCP tool `lane`.

### Slots

`agentlanes slot NAME N [--wait SEC] [--mem-free MB] [--max-mem MB] -- COMMAND...`

Runs `COMMAND` once one of `N` slots named `NAME` is free. Waiters are served in arrival order (FIFO); a waiter that dies
leaves the queue. The slot is a `flock` that `COMMAND` inherits, so it stays taken while `COMMAND` runs and the kernel frees
it when `COMMAND` dies, even if everything was SIGKILLed. A leftover holder record is shown as stale and cleaned.

- `--wait SEC`: give up after SEC seconds (default 1800) with exit code 75.
- `--mem-free MB`: after getting the slot, wait until this much memory is available.
- `--max-mem MB`: kill `COMMAND` above this size. Uses a systemd user scope (`MemoryMax`) when one is available,
  otherwise a watchdog that sums the RSS of the process tree every second and kills the group.
- `COMMAND` gets `AGENTLANES_SLOT=<slot number>` in its environment. Exit code is `COMMAND`'s.

`agentlanes slots [NAME] [--json]` shows holders, stale holders and waiters.

### Events

| Command | What it does |
|---|---|
| `events emit KIND [--topic T] [--msg TEXT] [key=value...]` | Append an event. Use dotted lower-case kinds, e.g. `build.done`. |
| `events tail [-n N] [--kind PREFIX] [--since 2h] [-f] [--json]` | Show recent events; `-f` follows. |
| `events wait --kind PREFIX [--topic T] [--by W] [--timeout SEC]` | Block until a *new* matching event; exit 124 on timeout. Use this instead of sleep loops. |
| `events stats [--since 24h]` | Counts per kind and per agent. |

agentlanes itself writes `claim.add/renew/done/conflict/expire/reap/blocked`, `slot.acquire/release/timeout/stale/oom/mem_wait`
and `job.add/take/done/drop/requeue`. The log is append-only JSON lines and rotates at 4 MB (`AGENTLANES_EVENTS_MAX_BYTES`).

### Jobs

`jobs add TITLE [--prio N]`, `jobs list [--all]`, `jobs take [ID] [--pid self|PID|none]`, `jobs done ID [--result T]`,
`jobs drop ID [--why T]`. Lower `--prio` is taken first. A taken job is tied to the taker's process; if it dies, the job
returns to the queue (`job.requeue`).

### Status, agents, notifications

- `agentlanes blame PATH`: which agents edited (or were refused) under PATH, from the editor hook's records.
- `agentlanes status [--watch [SEC]]`: running agents, claims, slots, jobs, last events and available memory; `--watch` redraws it every SEC seconds (default 2) like `top`.
- `agentlanes agents [--all] [--json]`: coding-agent processes with memory (process tree RSS), age and the claims they hold.
- Notifications: set `AGENTLANES_NOTIFY_CMD` (or `--notify-cmd`, or `"notify_cmd"` in `<state>/config.json`) to any shell
  command. It receives the event as JSON on stdin for `claim.conflict`, `claim.blocked`, `claim.reap`, `slot.stale`,
  `slot.timeout`, `slot.oom` and `job.requeue` (change with `AGENTLANES_NOTIFY_KINDS=kind1,kind2`). Example:
  `AGENTLANES_NOTIFY_CMD='jq -r .kind | xargs notify-send agentlanes'`.

### Board: a live web page

`agentlanes board` serves a read-only page on http://127.0.0.1:8765/ that redraws every 2 seconds: running agents with
their claims and memory, claims, slots (busy, free, stale, waiting), the job queue and recent events, with conflicts in
red. Standard library only; it binds to localhost and the page loads nothing from outside.

### Kernel-enforced lanes (Linux): `agentlanes run`

```sh
agentlanes run [--claim NAME]... [--write PATH]... [--allow-tmp] [--allow-common]
               [--no-net] [--allow-port N]... [--allow-bind N]... [--isolate] [--best-effort] [--dry-run] -- COMMAND...
```

Starts COMMAND (an agent such as `claude` or `codex`, a shell, a build) under a
[Landlock](https://docs.kernel.org/userspace-api/landlock.html) ruleset that applies to it and to every process it
starts. No root, no container, no daemon: Landlock is an unprivileged Linux security module (Linux 5.13+).

- **Read and execute everywhere**, so compilers, package managers and the agent itself keep working.
- **Write only** beneath: the paths of the agent's claims (`--claim NAME`, repeatable; default: every live claim held
  by `--by` / `$AGENTLANES_AGENT`), the agentlanes state directory (so the agent can still `claim`, `release` and emit
  events), `--write PATH` (repeatable), and with `--allow-tmp` a private temp dir exported as `TMPDIR` and deleted when
  the command exits. Devices in `/dev` (terminal, `/dev/null`) stay writable but nothing can be created there;
  `/dev/shm` is not writable.
- `--allow-common` also allows the per-user places agents and build tools write to, if they exist: `~/.cache`,
  `~/.claude`, `~/.claude.json`, `~/.codex`, `~/.cursor`, `~/.gemini`, `~/.aider`, `~/.npm`, `~/.local/state`, ...
  (extend with `AGENTLANES_RUN_COMMON=path1:path2`). It is a flag, not the default, because it is a wider lane than the
  claim. `claude -p` also runs without it (it then cannot save its session history).
- `--no-net` denies TCP connect and bind; `--allow-port 443` (repeatable) allows connecting to that port and implies
  `--no-net`; `--allow-bind N` allows listening on N. Needs Landlock ABI 4 (Linux 6.7+); on older kernels `run` warns
  and the network is not restricted. Landlock covers TCP only: UDP (including DNS) is not restricted.
- `--isolate` (ABI 6, Linux 6.12+): processes in the run cannot signal or connect to abstract unix sockets of processes
  outside it.
- Without Landlock (not Linux, kernel older than 5.13, or Landlock disabled at boot) `run` **refuses** and says why.
  `--best-effort` runs the command unconfined with a warning instead. `agentlanes doctor` prints the kernel's Landlock ABI and what it leaves open.
- The ruleset follows the kernel's best-effort pattern: `run` asks for the ABI version and uses every right that
  version knows (ABI 1 file writes, 2 cross-directory rename/link, 3 truncate, 4 TCP, 5 device ioctl, 6 scoping) and
  warns about what an older ABI leaves open. `--dry-run` prints the exact rules.
- Events: `run.start` (command, ABI, writable paths, network rule) and `run.stop` (exit code, duration). The exit
  code is the command's.

**What your kernel enforces** (`run` prints this line at start; `doctor` shows it too; mainline kernel versions, a distribution
kernel may backport newer ABIs, so trust `agentlanes doctor` over this table):

| Linux (mainline) | Landlock ABI | Write / create / remove in lanes | Rename or link across directories | `truncate` outside lanes | TCP (`--no-net`) | Device ioctl | Signals / abstract sockets (`--isolate`) |
|---|---|---|---|---|---|---|---|
| < 5.13, or Landlock disabled | none | `run` refuses (or `--best-effort`: unconfined) | - | - | - | - | - |
| 5.13 - 5.18 (Ubuntu 22.04 stock 5.15) | 1 | **yes** | always denied (EXDEV), even inside a lane | **not restricted**: a raw `truncate(2)` can empty a file outside the lane | no | no | no |
| 5.19 - 6.1 | 2 | yes | yes | **not restricted** | no | no | no |
| 6.2 - 6.6 | 3 | yes | yes | yes | no | no | no |
| 6.7 - 6.9 | 4 | yes | yes | yes | yes | no | no |
| 6.10 - 6.11 | 5 | yes | yes | yes | yes | yes | no |
| 6.12+ | 6 | yes | yes | yes | yes | yes | yes |

Full write confinement needs ABI 3 (Linux 6.2+). Below that, writes outside the lane are still refused (`>`, `>>`, `cp`, `rm`, `mv`, children
and grandchildren included; see `examples/landlock-demo.sh`), but a process that calls `truncate(2)` directly on a file it can
read can empty it. `doctor` reports this as a warning below ABI 3. Network and signal rules apply only if you ask for them
(`--no-net`, `--isolate`); on an older ABI `run` warns and leaves them unrestricted. Reads are never restricted, on any ABI.
(macOS has no Landlock: `run` refuses.) Row for 5.15 verified on a real kernel (ABI 1); the other rows follow the kernel documentation and the ABI
mocking tests (`tests/test_run.py`, `AbiMessages`), not a kernel of each version.


**The lanes are fixed when the command starts.** A claim the agent takes later does not widen a running agent's
sandbox: restart it, or run that sub-task under its own `agentlanes run --claim NEW -- ...`. A nested `run` can only
narrow (a path must be allowed by every layer). A file (not directory) claim allows writing that file in place, but not
tools that replace it through a temp file and rename (`sed -i`, most editors); claim the directory for those.

## State directory

First match wins: `--state-dir DIR`, `$AGENTLANES_STATE_DIR`, the nearest `.agentlanes/` directory above the current directory
(create one with `agentlanes init` for per-project state), then `$XDG_STATE_HOME/agentlanes` (default `~/.local/state/agentlanes`).
All agents that should see each other must use the same directory. Do not put it on a network filesystem: `flock` there
is not reliable.

## Claude Code plugin and MCP server

The CLI also speaks MCP, so agents can claim, check and release as native tools instead of shell commands.

```sh
pip install agentlanes-cli
# Claude Code: plugin = MCP tools + edit hook + a short skill telling the agent when to claim
/plugin marketplace add stazlabs/agentlanes
/plugin install agentlanes@stazlabs
# or only the MCP server, for any MCP client (Claude Code, Cursor, Codex, ...)
claude mcp add agentlanes -- agentlanes mcp
# or for the whole team: commit it in the project's .mcp.json (merged, other servers kept)
agentlanes init --mcp
```

Tools: `claim` (topic, paths, desc, ttl), `release` (topic, note), `renew`, `who`, `why`, `list_claims`, `status`, `jobs` (list/add/take/done/drop),
`lane` (new/list/done), `events`, `blame`. They run the same code as the CLI. A claim made through MCP lives as long as the agent that made it:
when the agent exits, its claims are released. `HELD by ...` comes back as a normal answer, not a tool error, so the
agent reads it and picks other work. Status: protocol and tools covered by tests (`tests/test_mcp.py`); the plugin
manifest passes `claude plugin validate`. Real session ([examples/mcp-two-agents](https://github.com/stazlabs/agentlanes/tree/main/examples/mcp-two-agents)): two Claude Code
agents got overlapping tasks on one file; B asked `who`, got `HELD by` A, waited and retried; A exited without releasing and
its lease was reaped at once; B then claimed, edited on top of A's change and released. Both changes landed, none overwritten.

## Hooks and instructions per agent

| Agent | How agentlanes is enforced | Set up |
|---|---|---|
| Claude Code | **Hook** (`PreToolUse` on Edit/Write/MultiEdit/NotebookEdit). Tested with a real session. | `agentlanes init --claude-code` |
| Codex | **Hook** (`PreToolUse` on `apply_patch`; file paths are read from the patch). Written to the Codex hooks documentation and unit-tested with sample payloads; not yet run in a real Codex session. | [examples/codex/config.toml](https://github.com/stazlabs/agentlanes/blob/main/examples/codex/config.toml) + `init --agents-md` |
| Cursor | **Hook, experimental** (`preToolUse` with matcher `Write`). Cursor documents the event and the `permission: allow/deny` answer, but not the field that carries the file path, so the adapter looks for `file_path`, `path` or `target_file`. Not yet run in real Cursor. | [examples/cursor/hooks.json](https://github.com/stazlabs/agentlanes/blob/main/examples/cursor/hooks.json) + `init --cursor` |
| Aider, other shell agents | **Instruction-only.** No pre-edit hook to attach to. | `init --agents-md`, then e.g. `aider --read AGENTS.md` |

Instruction-only means the agent is told to claim before editing and usually does, but nothing stops it if it does not.

### Claude Code hook

`agentlanes hook claude-code` reads the hook JSON on stdin. When the target file is covered by a claim held by a
different agent it answers `permissionDecision: "deny"` with the holder and the claim's description as the reason, which
Claude sees and can act on. Unclaimed paths and the agent's own claims produce no output, so the normal permission flow
is unchanged. "Own claim" means the claim was made from the same Claude Code process (or with the same
`$AGENTLANES_AGENT`). The hook can go in `.claude/settings.json` (project, what `init` writes) or `~/.claude/settings.json`
(user); see [examples/claude-code/settings.json](https://github.com/stazlabs/agentlanes/blob/main/examples/claude-code/settings.json).

### Fail-open or fail-closed

By default the hook **fails open**: if it cannot do its job, the edit goes ahead. That covers malformed hook input, a
corrupt `claims.json`, and an unreadable state directory. It also covers the case we hit ourselves: if `agentlanes` is
not on the `PATH` that the agent sees, the hook command fails to start, Claude Code treats that as a non-blocking hook
error, and edits pass silently. `agentlanes doctor` catches this by running the configured hook command once.

For fail-closed behaviour, use **strict mode**:

- `AGENTLANES_STRICT=1` in the agent's environment: a broken state or malformed input makes the hook deny the edit with
  a message that names the problem and says to run `agentlanes doctor`.
- `agentlanes init --claude-code --strict` writes a hook command that also covers the missing-command case: it checks
  `command -v agentlanes` first and exits 2 (Claude Code's "block" exit code, with the reason on stderr) if it is absent,
  then runs the hook with `AGENTLANES_STRICT=1`.

Strict mode is a choice between "a broken coordination tool stops all edits" and "a broken coordination tool is
silently ignored". Teams that rely on claims for correctness should pick strict; solo users usually want the default.

## Limits

- **Hooks alone are a coordination tool, not a security boundary.** The hooks cover the agents' file-editing tools. An
  agent that changes files through shell commands (`cp`, `sed -i`, `>` redirects, a build script) is not stopped by any
  hook, and a determined or confused agent can always ignore instructions.
- **On Linux 5.13+ `agentlanes run` enforces write lanes in the kernel via Landlock; hooks remain as a fast, friendly
  first line** (they explain who holds a path before the agent even tries). What Landlock under `run` does not cover:
  - **Reads.** Everything stays readable, including secrets in your home directory. `run` limits what an agent can
    change, not what it can see or send.
  - **Already-open file descriptors and other processes.** Files opened before `run` started, and processes that are
    not descendants of the run (your editor, a daemon, another agent, a build server the agent talks to over a socket
    or `docker` API) write wherever they are allowed to. Asking such a process to write is not blocked.
  - **Other users and root.** It confines one process tree of one user; it is not a multi-user boundary.
  - **Network** only with ABI 4+ and only TCP; **signals** to outside processes only with ABI 6 (`--isolate`).
  - Re-opening `/dev/stdout` or `/dev/stderr` fails when that stream is a regular file outside the lanes (write to the
    inherited descriptor instead, which works).
  - **Not Linux** (macOS, BSD, Windows): no Landlock. `run` refuses, or runs unconfined with `--best-effort`.
- Kernel enforcement that also covers reads, identity and sealed sessions is what Ranix (below) is for.
- Claims are advisory for agents without a hook (see the table above).
- **Same-file mode** (region claims) is enforced by the editor hook only; the kernel lane covers whole files, so a
  shell command inside `agentlanes run` can still change another agent's lines in a shared file. Symbol lookup outside
  Python is a heuristic. See [docs/DESIGN-same-file.md](docs/DESIGN-same-file.md).
- `events wait` and slot queues poll (0.2 s) instead of using inotify/kqueue; fine for tens of agents, not thousands.
- The state directory must be on a local filesystem; `flock` over NFS/SMB is not reliable (`doctor` warns).
- Windows is not supported (`fcntl.flock`, POSIX process groups).

## Platform support: what is tested where

**Linux (tested).** 0.4.0: all 139 tests pass on Linux aarch64 (kernel 6.8, Landlock ABI 4), Python 3.12, and on Linux
x86_64 (Ubuntu 22.04 stock kernel 5.15, Landlock ABI 1), Python 3.10, where 4 skip (three Landlock tests that need ABI 2
or 3, and the board's HTTP test where the host blocked TCP to 127.0.0.1). Tested with and without a systemd user session
for the memory cap. The Claude Code hook and `agentlanes run` are each tested in a real Claude Code session. Landlock
ABI 5 and 6 (device ioctl, `--isolate`) are unit-tested only: no such kernel was available. On ABI 1 the kernel refuses
every rename or hard link into another directory (EXDEV), even inside the lanes, and `run` warns about it; Ubuntu
22.04's HWE kernel (6.8) has ABI 4.

**macOS (separate `macos` workflow on GitHub macOS runners; passed with Python 3.10 and 3.12 on 11-24).** Every push runs the full unit suite, `agentlanes doctor`
and `demo.sh` on macOS: the suite passes (the Landlock tests skip, as they should), and the demo blocks all three
colliding edits and reclaims the crashed agent's lease. The macOS code paths use `ps -o stat= / lstart= / ppid=` with
`LC_ALL=C`, `lsof -d cwd`, `vm_stat`, and an RSS watchdog instead of systemd; `demo.sh` runs under macOS's bash 3.2.
**Not yet tested on macOS:** a real Claude Code session with the hook, `flock` on APFS under heavy load, and the RSS
watchdog's kill timing. Reports from Mac users are welcome (`agentlanes doctor` output is the quickest).

## FAQ

**Why not just use git worktrees or containers?**
Use them too. A worktree or container gives each agent its own copy of the files, which removes edit collisions inside
the tree. It does not share or divide what is left over: ports, a local database, the package and build caches, GPU and
memory, a test phone, and the human who is editing in the main tree at the same time. Two agents in two worktrees can
still both start a full build on an 8 GB machine, both bind port 3000, or both run migrations against the same dev
database. And at some point the work has to be merged back, which is where claims on paths help. agentlanes is the
coordination layer that sits next to worktrees, not a replacement for them. `agentlanes lane new NAME` gives you both
in one step: a worktree on its own branch, claimed, inside the project's shared state.

**Do I need a daemon or a server?** No. Every command reads and writes JSON files under a lock and exits.

**What happens when an agent crashes while holding something?** Claims taken with `--pid` end when that process
exits (also on `kill -9`); a slot is a lock inherited by the command, so the kernel frees it; a taken job goes back to
the queue.

**Does it work with agents I do not control?** Only as far as the agent follows instructions, unless it has a hook (see
the table).

**How is this different from other agent lock tools?**
Tools like [Lockpick](https://github.com/simke9445/lockpick), [agent-lock](https://github.com/kigster/agent-lock),
[Catenary MCP](https://docs.rs/crate/catenary-mcp) and [Bothread](https://www.indiehackers.com/product/bothread) also let
agents claim files before editing, and some add a shared chat or an approval step. Those locks are advisory: they protect
a file only from agents that check. agentlanes has the same claims (plus a Claude Code hook that refuses edits), and adds
three things they do not: `agentlanes run`, where the Linux kernel (Landlock) refuses writes outside the agent's claimed
paths even through shell commands; memory-capped slots for builds and tests, so parallel agents do not run the machine
out of memory; and a git worktree per agent (`lane`) that still shares the project's claims, slots and event log.

## How we use it

We are two founders who run many coding agents at once on one Raspberry Pi with 8 GB of RAM: interactive sessions,
batch agents, and agents started by other agents, next to a few dozen services. Without coordination they overwrote each
other's edits and started heavy builds together until the machine swapped itself to a stop. Now every agent claims the
paths it changes, heavy work goes through slots (one heavy build at a time, browsers capped), and the event log tells us
and the agents who did what. agentlanes is that setup with our internal names taken out.

## Relation to Ranix

agentlanes comes from the coordination layer we use for our own agents while building Ranix, an independent kernel where
AI agents and humans work on the same machine. On Ranix these primitives become kernel objects: a lease is owned by a
process and released by the kernel when it exits, a slot is a counting semaphore with a visible wait queue, and the event
log is a kernel ring stamped with the sender's identity. On Linux and macOS this package emulates them in user space with
files, `flock` and process start times. The command-line interface is meant to stay the same on both.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

139 tests, standard library only (no test extras to install). Most drive the real CLI in subprocesses: concurrent
claims from 16 processes, lease end on holder death and pid reuse, TTL expiry, FIFO slot order, slot capacity, stale holder reclaim after SIGKILL, dead waiters, the memory
watchdog, `events wait`, concurrent emitters, job requeue, the Claude Code, Codex and Cursor hooks, strict mode,
`init` (fresh project, idempotency, merging into a `settings.json` that already has other hooks, invalid JSON left
alone) and `doctor`. `tests/test_run.py` runs real commands under Landlock: writes inside a claimed path work, and
`echo >`, `>>`, `cp`, `sed -i`, `mv` in and out, `rm`, `mkdir`, hard and symbolic links, `mkfifo`, `touch` and
`truncate` outside it fail with `Permission denied`; renames and links between two lanes work (REFER); `claim`/`release`
work from inside; a claim taken inside does not widen the lane; nested runs only narrow; the private temp dir works and
is removed; `--no-net`/`--allow-port` against a local TCP listener; events and exit codes. ABI degradation (ABI 1 to 6),
the struct size per ABI and the unsupported-kernel paths (ENOSYS, disabled, not Linux, refuse vs `--best-effort`) are
unit-tested without the kernel. Kernel tests skip themselves where Landlock is missing. `tests/test_portability.py` covers the `ps`-based and macOS code paths.
`tests/test_same_file.py` covers region claims, re-anchoring, the line-level hook and the write lease;
`tests/test_handoff_why.py` covers `why` and handoff notes (CLI and MCP); `tests/test_perf.py` checks that the faster
paths (backwards event reads, memoised liveness, quiet slot polls) give the same answers as before.

`python3 tools/bench.py [--src DIR]` times the hot paths as an agent feels them (hook, claim/release, slots, events,
status, blame; real CLI processes, median and p90); point `--src` at a checkout of another version to compare.

## Renaming

The name is a working name. Change `NAME` in `src/agentlanes/__init__.py` (prog name, `AGENTLANES_*` environment prefix,
state directory and `.agentlanes` marker follow it), the two marked lines in `pyproject.toml`, and rename `src/agentlanes/`.

## License

Apache-2.0, see [LICENSE](https://github.com/stazlabs/agentlanes/blob/main/LICENSE). (The Ranix kernel itself is EUPL-1.2.)
