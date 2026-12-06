#!/usr/bin/env python3
"""Small benchmark of agentlanes' hot paths, as an agent feels them (wall time of real CLI processes).

    python3 tools/bench.py                       # this checkout's src/
    python3 tools/bench.py --src /path/to/src    # another copy (e.g. a git worktree of an older commit)
    python3 tools/bench.py --runs 25 --json out.json

Every scenario runs in a fresh throwaway state directory. Reported: median and p90 milliseconds over --runs runs.

  hook.unclaimed   Claude Code PreToolUse hook, Edit on a file nobody claimed, 40 other claims live (20 are leases)
  hook.blocked     same, but the file is claimed by another agent (deny answer)
  hook.region      PreToolUse + PostToolUse for an Edit outside two other agents' region claims in the same file
  claim+release    `claim T --paths P --pid PID` then `release T`, 40 other claims live
  who              `who PATH` with 40 claims live
  slot.cycle       `slot b 1 -- true` (acquire, run, release), uncontended
  slot.handoff     a waiter's command starts this many ms after the holder's command ended (FIFO wake-up latency)
  events.tail      `events tail -n 30` with 40 000 events in the log (about 6 MB, rotated file included)
  events.stats     `events stats --since 1h` on the same log
  status           `status` on the same log, 40 claims, one slot
  blame            `blame FILE` on the same log
"""
import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.realpath(__file__))
DEFAULT_SRC = os.path.join(os.path.dirname(HERE), 'src')


class Bench:
    def __init__(self, src, runs):
        self.src, self.runs = os.path.realpath(src), runs
        self.tmp = tempfile.mkdtemp(prefix='agentlanes-bench-')
        self.keep = subprocess.Popen(['sleep', '3600'])          # a live pid for lease claims

    def close(self):
        self.keep.kill()
        self.keep.wait()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fresh(self, name):
        d = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(d, 'state'))
        os.makedirs(os.path.join(d, 'work'))
        env = {k: v for k, v in os.environ.items() if not k.startswith('AGENTLANES_')}
        # pin "who am I" so the result does not depend on the agent this benchmark happens to run under
        env.update(AGENTLANES_STATE_DIR=os.path.join(d, 'state'), AGENTLANES_AGENT='bench',
                   AGENTLANES_AGENT_PID=str(os.getpid()))
        return d, env

    def other(self, env):
        return dict(env, AGENTLANES_AGENT_PID=str(self.keep.pid), AGENTLANES_AGENT='other')

    def argv(self, *args):
        return [sys.executable, '-c', 'import sys; sys.path.insert(0, %r); from agentlanes.cli import entry; entry()'
                % self.src] + list(args)

    def run(self, env, *args, inp=None, check=True):
        r = subprocess.run(self.argv(*args), env=env, input=inp, capture_output=True, text=True, timeout=120)
        if check and r.returncode not in (0, 1):
            raise RuntimeError('%s -> %d: %s' % (' '.join(args), r.returncode, r.stderr or r.stdout))
        return r

    def timed(self, env, *args, inp=None):
        t = time.perf_counter()
        self.run(env, *args, inp=inp)
        return (time.perf_counter() - t) * 1000

    def series(self, fn):
        fn()                                            # warm-up (bytecode cache, page cache)
        xs = sorted(fn() for _ in range(self.runs))
        return {'median': statistics.median(xs), 'p90': xs[min(len(xs) - 1, int(len(xs) * 0.9))]}

    # ------------------------------------------------------------ fixtures

    def claims(self, d, env, n=40):
        for i in range(n):
            p = os.path.join(d, 'work', 'f%02d.py' % i)
            open(p, 'w').close()
            args = ['claim', 't%02d' % i, '--paths', p, '--by', 'other%d' % (i % 4)]
            if i % 2:
                args += ['--pid', str(self.keep.pid)]
            self.run(self.other(env), *args)

    def event_log(self, d, n=40000):
        st = os.path.join(d, 'state')
        now = time.time()
        kinds = ['claim.add', 'claim.done', 'edit', 'slot.acquire', 'slot.release', 'job.add', 'claim.wait']
        half = n // 2
        for fname, rng in (('events.jsonl.1', range(0, half)), ('events.jsonl', range(half, n))):
            with open(os.path.join(st, fname), 'w') as fh:
                for i in rng:
                    k = kinds[i % len(kinds)]
                    e = {'t': round(now - (n - i) * 0.5, 3), 'kind': k, 'by': 'agent%d' % (i % 7), 'topic': 'topic%d' % (i % 50),
                         'msg': 'some description of the work being done here, number %d' % i}
                    if k == 'edit':
                        e.update(path=os.path.join(d, 'work', 'f%02d.py' % (i % 40)), tool='Edit', lines='%d-%d' % (i % 90, i % 90 + 3))
                    fh.write(json.dumps(e) + '\n')

    # ------------------------------------------------------------ scenarios

    def all(self):
        res = {}
        d, env = self.fresh('hook')
        self.claims(d, env)
        free = os.path.join(d, 'work', 'free.py')
        held = os.path.join(d, 'work', 'f03.py')
        pay = lambda p, ev='PreToolUse': json.dumps({'hook_event_name': ev, 'tool_name': 'Edit', 'session_id': 's1', 'cwd': d,
                                                     'tool_input': {'file_path': p, 'old_string': 'x', 'new_string': 'y'}})
        res['hook.unclaimed'] = self.series(lambda: self.timed(env, 'hook', 'claude-code', inp=pay(free)))
        r = self.run(env, 'hook', 'claude-code', inp=pay(held))
        assert 'deny' in r.stdout, r.stdout
        res['hook.blocked'] = self.series(lambda: self.timed(env, 'hook', 'claude-code', inp=pay(held)))

        shared = os.path.join(d, 'work', 'shared.py')
        with open(shared, 'w') as fh:
            for i in range(30):
                fh.write('def f%d():\n    return %d\n\n\n' % (i, i))
        self.run(self.other(env), 'claim', 'ra', '--path', shared + '::f2', '--by', 'agentA')
        self.run(self.other(env), 'claim', 'rb', '--path', shared + '#L60-70', '--by', 'agentB')

        def region():
            p = json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': 'Edit', 'session_id': 's1', 'cwd': d,
                            'tool_input': {'file_path': shared, 'old_string': '    return 25\n', 'new_string': '    return 25\n'}})
            t = time.perf_counter()
            r = self.run(env, 'hook', 'claude-code', inp=p)
            assert 'deny' not in r.stdout, r.stdout
            self.run(env, 'hook', 'claude-code', inp=p.replace('PreToolUse', 'PostToolUse'))
            return (time.perf_counter() - t) * 1000
        res['hook.region'] = self.series(region)

        tgt = os.path.join(d, 'work', 'mine.py')
        open(tgt, 'w').close()

        def cr():
            t = time.perf_counter()
            self.run(env, 'claim', 'mine', '--paths', tgt, '--pid', str(self.keep.pid))
            self.run(env, 'release', 'mine')
            return (time.perf_counter() - t) * 1000
        res['claim+release'] = self.series(cr)
        res['who'] = self.series(lambda: self.timed(env, 'who', held))

        d2, env2 = self.fresh('slot')
        res['slot.cycle'] = self.series(lambda: self.timed(env2, 'slot', 'b', '1', '--', 'true'))

        def handoff():
            holder = subprocess.Popen(self.argv('slot', 'h', '1', '--', 'sh', '-c', 'sleep 0.6; date +%s.%N'), env=env2,
                                      stdout=subprocess.PIPE, text=True)
            time.sleep(0.3)
            w = subprocess.run(self.argv('slot', 'h', '1', '--', 'date', '+%s.%N'), env=env2, capture_output=True,
                               text=True, timeout=60)
            end = float(holder.communicate()[0].split()[-1])
            return (float(w.stdout.split()[-1]) - end) * 1000
        res['slot.handoff'] = self.series(handoff)

        d3, env3 = self.fresh('events')
        self.claims(d3, env3)
        self.event_log(d3)
        self.run(env3, 'slot', 'heavy', '1', '--', 'true')
        res['events.tail'] = self.series(lambda: self.timed(env3, 'events', 'tail', '-n', '30'))
        res['events.stats'] = self.series(lambda: self.timed(env3, 'events', 'stats', '--since', '1h'))
        res['status'] = self.series(lambda: self.timed(env3, 'status'))
        res['blame'] = self.series(lambda: self.timed(env3, 'blame', os.path.join(d3, 'work', 'f05.py')))
        return res


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument('--src', default=DEFAULT_SRC, help='directory that contains the agentlanes package')
    a.add_argument('--runs', type=int, default=15)
    a.add_argument('--json', help='also write the results to this file')
    a.add_argument('--label', default='')
    o = a.parse_args()
    b = Bench(o.src, o.runs)
    try:
        res = b.all()
    finally:
        b.close()
    print('%-16s %10s %10s   %s' % ('scenario', 'median ms', 'p90 ms', o.label))
    for k, v in res.items():
        print('%-16s %10.1f %10.1f' % (k, v['median'], v['p90']))
    if o.json:
        with open(o.json, 'w') as fh:
            json.dump({'label': o.label, 'runs': o.runs, 'python': sys.version.split()[0], 'results': res}, fh, indent=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
