#!/usr/bin/env bash
# Kernel-lane demo: under `agentlanes run`, a command (and every child it starts) can write inside its claimed
# directory and nothing else. Needs Linux with Landlock; uses a throw-away project in a temp dir. Run from a clone:
#   examples/landlock-demo.sh
set -u
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AL="$here/bin/agentlanes"
[ "$(uname -s)" = Linux ] || { echo "Landlock is Linux-only; this is $(uname -s)."; exit 0; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/project/lane" "$work/project/outside"
cd "$work/project" || exit 1
export AGENTLANES_STATE_DIR="$work/state" AGENTLANES_AGENT=demo-agent
echo original > outside/keep.txt

echo '$ agentlanes claim T --paths lane'
"$AL" claim T --paths lane || exit 1
if ! "$AL" run --dry-run --claim T -- true >/dev/null 2>&1; then
    echo "Landlock is not available on this kernel; nothing to demonstrate."; exit 0
fi

fail=0
# expect_ok / expect_denied: run SCRIPT under the lane, check the outcome.
expect_ok() {
    echo; echo "\$ agentlanes run --claim T -- sh -c '$1'    # expect: allowed"
    if "$AL" run --claim T -- sh -c "$1"; then echo "  -> allowed (ok)"; else echo "  -> UNEXPECTEDLY FAILED"; fail=1; fi
}
expect_denied() {
    echo; echo "\$ agentlanes run --claim T -- sh -c '$1'    # expect: denied"
    if "$AL" run --claim T -- sh -c "$1"; then echo "  -> UNEXPECTEDLY ALLOWED"; fail=1; else echo "  -> denied (ok)"; fi
}

expect_ok     'echo hello > lane/new.txt && cat lane/new.txt'
expect_denied 'echo hacked > outside/new.txt'
expect_denied 'echo hacked >> outside/keep.txt'
expect_denied 'rm outside/keep.txt'
# Children and grandchildren inherit the confinement (it cannot be shed once applied):
expect_denied 'cp /etc/hostname outside/c'
expect_denied 'sh -c "sh -c \"echo hacked > outside/deep.txt\""'
expect_denied 'python3 -c "import subprocess; subprocess.run([\"touch\", \"outside/py.txt\"], check=True)"'
expect_denied '( setsid sh -c "echo hacked > outside/setsid.txt" )'

# Known limit, not a failure: truncate(2) is only restricted from Landlock ABI 3 (kernel 6.2). Report what this kernel does.
abi="$("$AL" run --dry-run --claim T -- true 2>&1 | grep -o 'Landlock ABI [0-9]*' | head -1)"
echo; echo "Kernel: ${abi:-Landlock ABI unknown}. Raw truncate(2) on a file outside the lane (needs ABI 3+ to be refused):"
echo hold > outside/trunc.txt
"$AL" run -q --claim T -- python3 -c 'import os; os.truncate("outside/trunc.txt", 0)' 2>/dev/null \
    && echo "  -> truncate(2) SUCCEEDED (size now $(stat -c %s outside/trunc.txt)): this kernel cannot stop it" \
    || echo "  -> truncate(2) denied"
rm -f outside/trunc.txt

echo; echo "outside/ afterwards: $(ls outside | tr '\n' ' ')  (keep.txt = '$(cat outside/keep.txt)')"
if [ "$(ls outside)" != "keep.txt" ] || [ "$(cat outside/keep.txt)" != original ]; then fail=1; echo "outside/ WAS MODIFIED"; fi
[ "$fail" = 0 ] && echo "OK: writes inside the lane worked, every write outside it was refused by the kernel." \
                || echo "FAILED: see above."
exit "$fail"
