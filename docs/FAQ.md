# FAQ

Answers are grounded in the code; file names are in `src/agentlanes/`. Where something could not be checked, it says so.

## How is this different from git worktrees?

`agentlanes lane new NAME` *is* a git worktree (one per agent, branch `lane/NAME`, under `.agentlanes/lanes/NAME`, git-ignored;
`lanes.py`). The addition is a claim on that directory, so the edit hook tells every other agent who holds it, and a
`run` under that claim makes the directory the only place the agent can write. Plain worktrees give you separate
checkouts but nothing that stops agent B from editing agent A's files by absolute path, and nothing for the things worktrees
do not separate: the machine's RAM during builds (slots, `slots.py`), and "who is doing what" (`claims.py`, `status`).
You can also skip lanes and use claims on paths in one shared checkout.

## ...from containers?

A container (or VM) gives stronger isolation: it can hide files, restrict reads, give a different filesystem view.
`agentlanes run` does none of that. It uses Landlock (`landlock.py`, `run.py`) to confine **writes** only: read and
execute stay allowed everywhere, so secrets in your home directory remain readable (README, "What Landlock under `run`
does not cover"). The trade is no root, no image, no mounts, no daemon, and the agent sees your real toolchain. If you need
read isolation or a multi-user boundary, use a container; the two compose (run `agentlanes run` inside one).

## ...from claude-squad-style managers?

I cannot ground a claim about other projects in this repository's code, so this is only what agentlanes does: it is not
a session or terminal manager and does not start, attach to or multiplex agents. It is a set of primitives (claims, slots, an
event log, a job queue; `claims.py`, `slots.py`, `core.py`, `jobs.py`) that agents and humans call from any
terminal, plus an optional read-only status page (`board.py`). It works with whatever launched the agents.

## What happens on macOS (no Landlock)?

- Claims, slots, events, jobs and lanes work; process liveness uses `ps`/`lsof`/`vm_stat` instead of `/proc` (`procs.py`),
  and the slot memory cap uses an RSS watchdog instead of systemd (`slots.py`, `_watch_rss`).
- `agentlanes run` **refuses** (exit 3): `landlock.abi_version()` raises `Unsupported('Landlock is a Linux feature ...')`
  (`landlock.py`, `run.py`). `--best-effort` runs the command unconfined with a warning. So on macOS the protection is the
  edit hook plus instructions, which only cover the agents' file-editing tools, not shell redirects.
- The README says the unit suite and `demo.sh` pass on GitHub macOS runners. That is a CI claim I did not re-run (no macOS here).

## What does it cost (memory/CPU)?

There is no daemon. Each command is a short Python process that takes a `flock`, edits a JSON file and exits
(`core.py`). Measured on this machine (Python 3.10, 5.15 kernel): `claim`/`list` about 0.16 s and 12 MB peak RSS,
`status` 0.23 s and 12 MB, against 0.06 s and 9 MB for bare `python3 -c pass`. The cost is mostly interpreter start-up.
The things that do keep running while you use them: `slot` (a wrapper per waiting or running command, polls every 0.25 s,
`slots.py`), `events wait` / `-f` (polls every 0.2 s, `cli.py`), `--max-mem` without systemd (a watchdog that sums RSS
once a second), and the optional `agentlanes board` HTTP server. Every `PreToolUse` edit hook is one more such process
start-up per edit (hook timeout 10 s, `plugin/hooks/hooks.json`). The event log rotates at 4 MiB (`core.emit`).
I did not measure behaviour with hundreds of agents; the README says polling is meant for tens.

## What data leaves the machine?

None that I could find. Checked: `grep -rnE "urllib|http.client|ssl|smtplib|ftplib|requests|socket\.|telemetry|analytics"`
over `src/`, `plugin/` and `bin/` has no matches; `pyproject.toml` has `dependencies = []`. The only network code is the
optional `board` command, a `ThreadingHTTPServer` bound to `127.0.0.1` by default with no write actions (`board.py`);
you can pass `--host` to expose it, so don't. Two ways data can leave that the code does not control: `notify_cmd`
(`AGENTLANES_NOTIFY_CMD` or `config.json`) runs a shell command you configure with event JSON on stdin (`core._notify`),
and the agents themselves (Claude Code, Codex, ...) talk to their own providers as usual. `pip install` fetches the
package from PyPI, obviously. Event text includes claim descriptions and the command line (first 200 chars) of `run`,
so don't put secrets in them: the log is a plain file in `.agentlanes/`.

## Failure modes

**Crashed agent / stale lease.** A claim made with `--pid` ends as soon as that process is gone, including `kill -9`; a
recycled pid is detected by comparing the process start time (`claims._dead`, `procs.same_process`). Dead claims are dropped
the next time anyone reads the claims (`claim.reap` event). Claims without `--pid` expire after `--ttl` minutes (default 120;
lanes 24 h, `lanes.new`), so a forgotten claim blocks others for up to that long unless someone runs
`release --force`. Slots are `flock`s held by the command, so the kernel frees them when it dies; leftover holder records
are shown as stale and cleaned (`slots.py`). Jobs taken by a dead agent go back to the queue (`job.requeue`, `jobs.py`).

**Broken coordination state.** The hook fails open by default: if state is unreadable it allows the edit, because a
coordination tool should not stop all work (`hook.py`). `AGENTLANES_STRICT=1` / `init --strict` flips that to deny with
an explanation. If `agentlanes` is not on `PATH`, the hook never runs at all (stated in `hook.py`); `doctor` checks this.

**Two machines.** Not supported. State is a directory of files guarded by `flock`, and a claim's liveness check looks at
local pids. Two machines sharing one directory over NFS/SMB would not get reliable locks, and one machine cannot see the
other's processes. `doctor` warns when the state directory is on nfs/cifs/smb/sshfs/9p/virtiofs and tests that `flock`
really excludes a second process (`onboard.py`). Use one machine, or independent state per machine.

**Landlock limits.** The ruleset is fixed when the command starts: a claim taken later does not widen it (`run.py`
docstring). Older kernels leave holes the tool warns about at start-up. Verified on this machine (Linux 5.15, Landlock
ABI 1): writes outside the lane fail from the process, its children and grandchildren (`examples/landlock-demo.sh`,
`tests/test_run.py::test_descendants_stay_confined`), but a raw `truncate(2)` on a file outside the lane **succeeds**
here and empties it, because truncate is only restricted from ABI 3 (Linux 6.2); `truncate(1)` and shell redirects
are refused since they open the file for writing. Also on ABI 1, renaming or hard-linking across directories always fails
(EXDEV). Network rules need ABI 4 (6.7), signal scoping ABI 6 (6.12). Check yours with `agentlanes doctor` or
`agentlanes run --dry-run`.

## Which kernel do I need? What exactly is enforced?

`agentlanes run` prints one line at start (`Landlock ABI N: enforced: ...; NOT enforced: ...`), and `agentlanes doctor` prints the
same line with a warning below ABI 3 (`landlock.py`: `abi_line`, `describe_abi`). The table is in the README under
"What your kernel enforces". Short version: writes are confined from Linux 5.13; `truncate` from 6.2; TCP from 6.7; device ioctl
from 6.10; signal scoping from 6.12. The stock Ubuntu 22.04 kernel (5.15) is ABI 1: writes are confined, but a direct `truncate(2)`
call on a file outside the lane still works.
