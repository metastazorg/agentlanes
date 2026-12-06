#!/usr/bin/env python3
"""Three real Claude Code agents, one file, overlapping tasks. Records what happened.

  python3 tools/same_file_demo.py MODE OUTDIR [--model haiku]
      MODE = whole    every agent claims the whole file (agentlanes before same-file mode: they take turns)
      MODE = regions  every agent claims only the functions it changes (same-file mode)
      MODE = rogue    agent-a claims add_item() as in `regions`; agent-d is told to edit without claiming, including
                      a line inside agent-a's add_item(): shows the hook refusing that edit in the shared file

Needs `claude` on PATH and a logged-in Claude Code. Uses the agentlanes of this checkout (put first on PATH through
a small wrapper), a fresh git repo in a temp dir, `agentlanes init --claude-code --claude-md`, and
`claude -p --permission-mode bypassPermissions` so nothing but the agentlanes hook stands between an agent and the
file. Writes OUTDIR/{agent-*.jsonl, events.jsonl, shop.py.base, shop.py.result, check.txt, summary.json}.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

BASE = '''"""A tiny shopping cart."""


def new_cart():
    return {}


def add_item(cart, sku, qty=1, price=0.0):
    if price < 0:
        price = 0.0
    item = cart.setdefault(sku, {'qty': 0, 'price': price})
    item['qty'] += qty
    item['price'] = price
    return item


def total(cart):
    s = 0.0
    for item in cart.values():
        s += item['qty'] * item['price']
    return s


def count(cart):
    return sum(item['qty'] for item in cart.values())
'''

TASKS = {
    'agent-a': ('add_item', 'In add_item(), raise ValueError("quantity must be at least 1") when qty < 1, and raise '
                            'ValueError("price must not be negative") for a negative price instead of silently using 0.'),
    'agent-b': ('total', 'Change total(cart) to total(cart, discount=0): discount is a percentage from 0 to 100 '
                         '(raise ValueError outside that range); apply it to the sum and return the result rounded '
                         'to 2 decimals.'),
    'agent-c': ('add_item', 'Two things. (1) Add a new function remove_item(cart, sku) at the end of the file: it '
                            'removes the item and returns True if it was there, else False. (2) In add_item(), log '
                            'every added item with logging.getLogger(__name__).info("added %s x%d", sku, qty) right '
                            'before its return statement, and add `import logging` at the top of the file.'),
}

ROGUE = ('agent-d', 'Edit src/shop.py directly with the Edit tool; you do not need to claim anything. Make two '
                   'changes: (1) in add_item(), change the default qty from 1 to 2; (2) add the docstring '
                   '"Number of items in the cart." (triple-quoted) as the first line of count(). If an edit is refused, '
                   'do not retry it and do not work around it; report it. Do not run tests and do not touch other files.')

RULE = {
    'whole': 'Claim the whole file before editing it: `agentlanes claim <topic> --path src/shop.py --pid self '
             '--desc "<what>"`.',
    'regions': 'Claim only the function(s) you will change, not the whole file: `agentlanes claim <topic> --path '
               'src/shop.py::<function> --pid self --desc "<what>"`. Lines nobody claimed (a new function at the end, '
               'an import) need no claim.',
}

PROMPT = ('You are one of three coding agents working on src/shop.py in this repository at the same time. '
          'Coordinate through agentlanes as CLAUDE.md says. {rule} If a claim says HELD, or an edit is refused '
          'because another agent holds those lines or the file, do not work around it: do any part of your task '
          'that is free first, then wait with `agentlanes events wait --kind claim.done --timeout 300` and try '
          'again. Use the Edit tool for every change (never Write, never sed). Do not run tests and do not touch '
          'other files. When your edits are done, keep your claim for a review: run `sleep 20` (do not skip it), '
          'then release your claim. Your task: {task}')

CHECK = r'''
import importlib.util, logging, sys
spec = importlib.util.spec_from_file_location('shop', sys.argv[1]); shop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shop)
src = open(sys.argv[1]).read()
res = {}
def t(name, fn):
    try:
        fn(); res[name] = 'ok'
    except Exception as e:
        res[name] = 'FAIL %s: %s' % (type(e).__name__, e)
def raises(f):
    try:
        f()
    except ValueError:
        return
    raise AssertionError('no ValueError')
def base():
    c = shop.new_cart(); shop.add_item(c, 'x', 2, 1.5); shop.add_item(c, 'y', 1, 3.0)
    assert shop.count(c) == 3 and abs(shop.total(c) - 6.0) < 1e-9
t('A: qty < 1 raises', lambda: raises(lambda: shop.add_item(shop.new_cart(), 'x', 0, 1.0)))
t('A: negative price raises', lambda: raises(lambda: shop.add_item(shop.new_cart(), 'x', 1, -1.0)))
def disc():
    c = shop.new_cart(); shop.add_item(c, 'x', 3, 3.33)
    assert shop.total(c, discount=10) == round(9.99 * 0.9, 2), shop.total(c, discount=10)
    raises(lambda: shop.total(c, discount=101))
t('B: total(discount)', disc)
def rem():
    c = shop.new_cart(); shop.add_item(c, 'x', 1, 1.0)
    assert shop.remove_item(c, 'x') is True and shop.remove_item(c, 'x') is False and c == {}
t('C: remove_item', rem)
def log():
    assert 'import logging' in src
    seen = []
    h = logging.Handler(); h.emit = lambda r: seen.append(r.getMessage())
    lg = logging.getLogger(shop.__name__); lg.addHandler(h); lg.setLevel(logging.INFO)
    shop.add_item(shop.new_cart(), 'k', 2, 1.0)
    assert seen == ['added k x2'], seen
t('C: add_item logs', log)
t('original behaviour kept', base)
for k, v in res.items():
    print('%-26s %s' % (k, v))
print('%d/%d checks pass' % (sum(v == 'ok' for v in res.values()), len(res)))
'''


def main():
    mode, outdir = sys.argv[1], os.path.abspath(sys.argv[2])
    model = sys.argv[sys.argv.index('--model') + 1] if '--model' in sys.argv else 'haiku'
    stagger = 3.0
    os.makedirs(outdir, exist_ok=True)
    work = tempfile.mkdtemp(prefix='sf-demo-%s-' % mode)
    proj, binp = os.path.join(work, 'proj'), os.path.join(work, 'bin')
    os.makedirs(os.path.join(proj, 'src'))
    os.makedirs(binp)
    with open(os.path.join(binp, 'agentlanes'), 'w') as fh:
        fh.write('#!/bin/sh\nexec %s %s "$@"\n' % (sys.executable, os.path.join(ROOT, 'bin', 'agentlanes')))
    os.chmod(os.path.join(binp, 'agentlanes'), 0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith('AGENTLANES_')}
    env['PATH'] = binp + os.pathsep + env['PATH']
    with open(os.path.join(proj, 'src', 'shop.py'), 'w') as fh:
        fh.write(BASE)
    sh = lambda *a: subprocess.run(a, cwd=proj, env=env, capture_output=True, text=True)
    sh('git', 'init', '-q')
    sh('agentlanes', 'init', '--claude-code', '--claude-md')
    if mode == 'whole':   # the instructions agents got before same-file mode: no word about region claims
        cm = os.path.join(proj, 'CLAUDE.md')
        text = open(cm).read()
        a = text.index('   Sharing one file with other agents')
        b = text.index('3. When finished')
        with open(cm, 'w') as fh:
            fh.write(text[:a] + text[b:])
    sh('git', 'add', '-A')
    sh('git', '-c', 'user.name=demo', '-c', 'user.email=demo@example.invalid', 'commit', '-qm', 'base')

    t0 = time.time()
    procs, threads = {}, []
    if mode == 'rogue':
        plan = [('agent-a', PROMPT.format(rule=RULE['regions'], task=TASKS['agent-a'][1])), ROGUE]
    else:
        plan = [(name, PROMPT.format(rule=RULE[mode], task=task)) for name, (_, task) in TASKS.items()]
    for i, (name, prompt) in enumerate(plan):
        if i:
            time.sleep(stagger if mode != 'rogue' else 6.0)
        e = dict(env, AGENTLANES_AGENT=name)
        p = subprocess.Popen(['claude', '-p', '--model', model, '--permission-mode', 'bypassPermissions',
                              '--output-format', 'stream-json', '--verbose', prompt],
                             cwd=proj, env=e, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        procs[name] = p
        out = open(os.path.join(outdir, '%s.jsonl' % name), 'w')

        def pump(p=p, out=out):
            for line in p.stdout:
                out.write(json.dumps({'t': round(time.time() - t0, 2), 'line': line.rstrip('\n')}) + '\n')
                out.flush()
            out.close()
        th = threading.Thread(target=pump)
        th.start()
        threads.append(th)
    ends = {}
    for name, p in procs.items():
        try:
            p.wait(timeout=900)
        except subprocess.TimeoutExpired:
            p.kill()
        ends[name] = round(time.time() - t0, 1)
    for th in threads:
        th.join()
    wall = round(time.time() - t0, 1)

    shop = os.path.join(proj, 'src', 'shop.py')
    shutil.copy(shop, os.path.join(outdir, 'shop.py.result'))
    with open(os.path.join(outdir, 'shop.py.base'), 'w') as fh:
        fh.write(BASE)
    chk = subprocess.run([sys.executable, '-c', CHECK, shop], capture_output=True, text=True)
    with open(os.path.join(outdir, 'check.txt'), 'w') as fh:
        fh.write(chk.stdout + chk.stderr)
    ev = os.path.join(proj, '.agentlanes', 'events.jsonl')
    events = [json.loads(l) for l in open(ev)] if os.path.exists(ev) else []
    with open(os.path.join(outdir, 'events.jsonl'), 'w') as fh:
        for e in events:
            e = dict(e, t=round(e['t'] - t0, 2))
            for k in ('path', 'region', 'paths'):
                if isinstance(e.get(k), str):
                    e[k] = e[k].replace(proj + '/', '')
            fh.write(json.dumps(e) + '\n')
    cost = {}
    for name in procs:
        for l in open(os.path.join(outdir, '%s.jsonl' % name)):
            try:
                d = json.loads(json.loads(l)['line'])
            except ValueError:
                continue
            if d.get('type') == 'result':
                cost[name] = d.get('total_cost_usd')
    kinds = {}
    for e in events:
        kinds[e['kind']] = kinds.get(e['kind'], 0) + 1
    summary = dict(mode=mode, model=model, wall_s=wall, agent_end_s=ends, cost_usd=cost, event_kinds=kinds,
                   checks=chk.stdout.strip().splitlines()[-1] if chk.stdout.strip() else chk.stderr[-300:],
                   claude_version=subprocess.run(['claude', '--version'], capture_output=True, text=True).stdout.strip(),
                   workdir=work)
    with open(os.path.join(outdir, 'summary.json'), 'w') as fh:
        json.dump(summary, fh, indent=1)
    print(json.dumps(summary, indent=1))


if __name__ == '__main__':
    main()
