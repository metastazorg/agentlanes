#!/usr/bin/env python3
"""Measurements behind docs/DESIGN-same-file.md. Standard library + git only. Deterministic (fixed seeds).

  python3 tools/measure_same_file.py [anchor|race|merge|latency|all]

anchor   How well a region follows its code through other agents' edits: raw line numbers vs diff re-anchoring vs
         symbol lookup, against exact ground truth (every line carries a hidden id in the simulator).
race     Lost updates when 3 processes read-modify-write one file at the same time (each on its own line), with and
         without the per-file write lease the hook takes.
merge    Direction 2 (a worktree per agent + 3-way merge at land): `git merge-file` on pairs of edits to real files,
         compared with what region claims in one working copy do with the same pair.
latency  Wall time of one `agentlanes hook claude-code` call on a file with regions (includes interpreter start).
"""
import json
import os
import random
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
from agentlanes import regions as R  # noqa: E402

SRC = sorted(os.path.join(ROOT, 'src', 'agentlanes', f) for f in os.listdir(os.path.join(ROOT, 'src', 'agentlanes'))
             if f.endswith('.py'))


def top_level_defs(text):
    s = R.py_symbols(text) or {}
    return sorted((v, k) for k, v in s.items() if '.' not in k)


# ------------------------------------------------------------------ anchor

def anchor(trials_per_region=4, n_edits=12, seed=1):
    rnd = random.Random(seed)
    stats = {m: {'exact': 0, 'covers': 0, 'extra_lines': 0} for m in ('raw', 'diff', 'symbol')}
    total = parses = 0
    for f in SRC:
        base = open(f, encoding='utf-8').read().splitlines(keepends=True)
        defs = top_level_defs(''.join(base))
        for (s, e), name in defs:
            for _ in range(trials_per_region):
                doc = [(i, t) for i, t in enumerate(base)]        # (hidden id, text)
                nid = len(base)
                region_ids = set(range(s - 1, e))
                snap = ''.join(t for _, t in doc)
                for _ in range(n_edits):
                    k = rnd.random()
                    pos = rnd.randrange(len(doc) + 1)
                    inside = bool(doc[:pos]) and pos < len(doc) and doc[pos - 1][0] in region_ids and doc[pos][0] in region_ids
                    if k < 0.35:      # another agent inserts code (sometimes a copy of an existing function)
                        if inside:
                            continue
                        if rnd.random() < 0.3:        # a whole function, only where a top-level def may start
                            tops = [i for i, (_, t) in enumerate(doc) if t.startswith(('def ', 'class ', '@'))
                                    and (i == 0 or not doc[i - 1][1].startswith('@'))] + [len(doc)]
                            pos = rnd.choice(tops)
                            (cs, ce), cname = rnd.choice(defs)
                            block = base[cs - 1:ce] + ['\n', '\n']     # copy-paste, then rename (body identical)
                            block = [t.replace(' %s(' % cname, ' %s_v%d(' % (cname, nid), 1) for t in block]
                        else:                         # a statement, indented like the line it goes before
                            nxt = next((t for _, t in doc[pos:] if t.strip()), '')
                            ind = nxt[:len(nxt) - len(nxt.lstrip())]
                            if nxt.lstrip().startswith(('else', 'elif', 'except', 'finally', ')', ']', '}')):
                                continue
                            block = ['%sx_%d = %d\n' % (ind, nid, nid)]
                        for t in block:
                            doc.insert(pos, (nid, t))
                            pos += 1
                            nid += 1
                    elif k < 0.55:    # another agent deletes a line outside the region (comment or blank: stays valid)
                        cand = [i for i, (h, t) in enumerate(doc) if h not in region_ids and t.strip()[:1] in ('', '#')]
                        if cand:
                            del doc[rnd.choice(cand)]
                    elif k < 0.8:     # another agent changes a line outside the region
                        cand = [i for i, (h, _) in enumerate(doc) if h not in region_ids]
                        if cand:
                            i = rnd.choice(cand)
                            doc[i] = (doc[i][0], doc[i][1].rstrip('\n') + '  # touched\n')
                    else:             # the holder edits inside its own region (change or add a body line)
                        cand = [i for i, (h, _) in enumerate(doc) if h in region_ids][1:]
                        if cand:
                            i = rnd.choice(cand)
                            if rnd.random() < 0.5:
                                doc[i] = (doc[i][0], doc[i][1].rstrip('\n') + '  # mine\n')
                            elif not doc[i][1].lstrip().startswith(('else', 'elif', 'except', 'finally', ')', ']', '}')) \
                                    and doc[i][1].strip():
                                t = doc[i][1]
                                doc.insert(i, (nid, '%sy_%d = 0\n' % (t[:len(t) - len(t.lstrip())], nid)))
                                region_ids.add(nid)
                                nid += 1
                cur = ''.join(t for _, t in doc)
                parses += R.py_symbols(cur) is not None
                idx = [i + 1 for i, (h, _) in enumerate(doc) if h in region_ids]
                truth = (idx[0], idx[-1])
                ops = R.opcodes(R.lines_of(snap), R.lines_of(cur))
                got = {'raw': (s, e), 'diff': R.map_range(ops, s, e),
                       'symbol': R.find_symbol(f, cur, name) or R.map_range(ops, s, e)}
                total += 1
                for m, g in got.items():
                    stats[m]['exact'] += g == truth
                    covers = g[0] <= truth[0] and g[1] >= truth[1]
                    stats[m]['covers'] += covers
                    if covers:
                        stats[m]['extra_lines'] += (g[1] - g[0]) - (truth[1] - truth[0])
    print('anchor: %d regions (top-level defs of %d files) x %d edits by others and the holder; file still parses '
          'afterwards in %.0f%%' % (total, len(SRC), n_edits, 100.0 * parses / total))
    for m, st in stats.items():
        print('  %-7s exact %5.1f%%   covers every region line %5.1f%%   extra lines when covering: %.2f avg'
              % (m, 100.0 * st['exact'] / total, 100.0 * st['covers'] / total, st['extra_lines'] / max(st['covers'], 1)))
    return stats, total


# ------------------------------------------------------------------ race

RACE_WORKER = r'''
import os, sys, time, random
sys.path.insert(0, sys.argv[1])
from agentlanes import regions as R
path, me, n, lease = sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5] == '1'
rnd = random.Random(me)
for _ in range(n):
    if lease:
        ok, _h = R.write_lease(path, me, wait=10)
        assert ok
    with open(path) as fh:                       # the tool reads the file ...
        lines = fh.read().splitlines(True)
    time.sleep(0.002)                            # ... computes its replacement (Claude Code: ~ms) ...
    i = [k for k, l in enumerate(lines) if l.startswith(me + '=')][0]
    lines[i] = '%s=%d\n' % (me, int(lines[i].split('=')[1]) + 1)
    tmp = '%s.%s.tmp' % (path, me)
    with open(tmp, 'w') as fh:                   # ... and writes the whole file back
        fh.write(''.join(lines))
    os.replace(tmp, path)
    if lease:
        R.write_release(path, me)
    time.sleep(rnd.random() * 0.01)
'''


def race(n=60, agents=('a', 'b', 'c')):
    res = {}
    for lease in (False, True):
        d = tempfile.mkdtemp(prefix='sf-race-')
        env = dict(os.environ, AGENTLANES_STATE_DIR=os.path.join(d, 'state'))
        path = os.path.join(d, 'shared.txt')
        with open(path, 'w') as fh:
            fh.write(''.join('%s=0\n' % a for a in agents))
        w = os.path.join(d, 'w.py')
        with open(w, 'w') as fh:
            fh.write(RACE_WORKER)
        t0 = time.time()
        ps = [subprocess.Popen([sys.executable, w, os.path.join(ROOT, 'src'), path, a, str(n), '1' if lease else '0'],
                               env=env) for a in agents]
        for p in ps:
            p.wait()
        dt = time.time() - t0
        vals = dict(l.strip().split('=') for l in open(path))
        kept = sum(int(v) for v in vals.values())
        res[lease] = (len(agents) * n - kept, len(agents) * n, dt)
        print('race: %d agents x %d edits on one file, %s write lease: %d of %d edits lost (%.1f s)'
              % (len(agents), n, 'WITH' if lease else 'without', len(agents) * n - kept, len(agents) * n, dt))
    return res


# ------------------------------------------------------------------ merge

def _merge_file(base, a, b):
    d = tempfile.mkdtemp(prefix='sf-merge-')
    paths = []
    for n, t in (('a', a), ('base', base), ('b', b)):
        p = os.path.join(d, n)
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write(t)
        paths.append(p)
    r = subprocess.run(['git', 'merge-file', '-p', *paths], capture_output=True, text=True)
    return r.returncode == 0, r.stdout


def _edit_def(lines, s, e, tag):
    """An agent's typical change to one function: change its last line, add a line after the def line."""
    out = list(lines)
    out[e - 1] = out[e - 1].rstrip('\n') + '  # %s\n' % tag
    body_ind = len(out[s]) - len(out[s].lstrip()) if s < len(out) else 4
    out.insert(s, ' ' * body_ind + '_%s = 1\n' % tag)
    return out


def merge():
    rows = {'different functions, adjacent': [0, 0], 'different functions, apart': [0, 0],
            'same function, different lines': [0, 0], 'both add a function at the end of the file': [0, 0],
            'both add an import at the top': [0, 0]}
    for f in SRC:
        base = open(f, encoding='utf-8').read().splitlines(keepends=True)
        defs = top_level_defs(''.join(base))
        bt = ''.join(base)
        for i in range(len(defs)):
            for j in range(i + 1, len(defs)):
                (s1, e1), _ = defs[i]
                (s2, e2), _ = defs[j]
                a = _edit_def(base, s1, e1, 'A')
                b = _edit_def(base, s2, e2, 'B')
                ok, _ = _merge_file(bt, ''.join(a), ''.join(b))
                key = 'different functions, adjacent' if j == i + 1 else 'different functions, apart'
                rows[key][0] += 1
                rows[key][1] += ok
        for (s, e), _ in defs:
            if e - s < 4:
                continue
            a = list(base)
            a[s] = a[s].rstrip('\n') + '  # A\n'                    # first body line
            b = list(base)
            b[e - 1] = b[e - 1].rstrip('\n') + '  # B\n'            # last line
            ok, _ = _merge_file(bt, ''.join(a), ''.join(b))
            rows['same function, different lines'][0] += 1
            rows['same function, different lines'][1] += ok
        ok, _ = _merge_file(bt, bt + '\n\ndef added_by_a():\n    pass\n', bt + '\n\ndef added_by_b():\n    pass\n')
        rows['both add a function at the end of the file'][0] += 1
        rows['both add a function at the end of the file'][1] += ok
        k = next((n for n, l in enumerate(base) if l.startswith(('import ', 'from '))), 0)
        a, b = list(base), list(base)
        a.insert(k, 'import zlib\n')
        b.insert(k, 'import bisect\n')
        ok, _ = _merge_file(bt, ''.join(a), ''.join(b))
        rows['both add an import at the top'][0] += 1
        rows['both add an import at the top'][1] += ok
    print('merge: git merge-file (3-way, what `land` would do) on pairs of edits to %d real files' % len(SRC))
    for k, (n, ok) in rows.items():
        print('  %-44s %4d pairs, merged clean %5.1f%%' % (k, n, 100.0 * ok / max(n, 1)))
    return rows


# ------------------------------------------------------------------ latency

def latency(n=20):
    d = tempfile.mkdtemp(prefix='sf-lat-')
    env = {k: v for k, v in os.environ.items() if not k.startswith('AGENTLANES_')}
    env.update(AGENTLANES_STATE_DIR=os.path.join(d, 'state'), AGENTLANES_AGENT='bob')
    f = os.path.join(d, 'claims.py')
    with open(os.path.join(ROOT, 'src', 'agentlanes', 'claims.py')) as src, open(f, 'w') as dst:
        dst.write(src.read())
    cli = [sys.executable, os.path.join(ROOT, 'bin', 'agentlanes')]
    subprocess.run(cli + ['claim', 'alice-add', '--by', 'alice', '--path', f + '::add'], env=env, capture_output=True)
    subprocess.run(cli + ['claim', 'bob-rel', '--by', 'bob', '--path', f + '::release'], env=env, capture_output=True)
    ev = {'hook_event_name': 'PreToolUse', 'tool_name': 'Edit', 'cwd': d,
          'tool_input': {'file_path': f, 'old_string': "        out('not held by you' if c else 'not held')",
                         'new_string': "        out('not yours' if c else 'not held')"}}
    post = dict(ev, hook_event_name='PostToolUse')
    times = []
    for _ in range(n):
        for e in (ev, post):
            t = time.time()
            subprocess.run(cli + ['hook', 'claude-code'], input=json.dumps(e), env=env, capture_output=True, text=True)
            times.append(time.time() - t)
    times.sort()
    base = []
    for _ in range(n):
        t = time.time()
        subprocess.run(cli + ['--version'], env=env, capture_output=True)
        base.append(time.time() - t)
    base.sort()
    print('latency: hook call on a file with 2 region claims: median %.0f ms, p90 %.0f ms (bare `agentlanes --version`: %.0f ms)'
          % (1000 * times[len(times) // 2], 1000 * times[int(len(times) * 0.9)], 1000 * base[len(base) // 2]))
    return times


if __name__ == '__main__':
    what = sys.argv[1] if len(sys.argv) > 1 else 'all'
    for name, fn in (('anchor', anchor), ('race', race), ('merge', merge), ('latency', latency)):
        if what in (name, 'all'):
            fn()
