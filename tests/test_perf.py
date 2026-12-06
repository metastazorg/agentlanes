"""0.4.0 hot-path changes: backwards event reads, memoised liveness, quiet slot polls, lease of a dead holder,
cached state dir, malformed records. Behaviour must be the same as before, only cheaper."""
import json
import os
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'src'))
from test_agentlanes import Base  # noqa: E402

from agentlanes import claims, core, procs, regions, slots  # noqa: E402


class InProcess(Base):
    """Runs agentlanes functions in this process against the throwaway state dir."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {'AGENTLANES_STATE_DIR': self.state, 'AGENTLANES_AGENT': 'tester'})
        p.start()
        self.addCleanup(p.stop)

    def write_log(self, name, events):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, name), 'w') as fh:
            for e in events:
                fh.write(json.dumps(e) + '\n')


class RecentEvents(InProcess):
    def test_tail_spans_rotation_and_keeps_order(self):
        now = time.time()
        self.write_log('events.jsonl.1', [{'t': now - 100 + i, 'kind': 'old.%d' % i} for i in range(5)])
        self.write_log('events.jsonl', [{'t': now - 50 + i, 'kind': 'new.%d' % i} for i in range(3)])
        self.assertEqual([e['kind'] for e in core.recent_events(5)], ['old.3', 'old.4', 'new.0', 'new.1', 'new.2'])
        self.assertEqual(len(core.recent_events(None)), 8)
        self.assertEqual([e['kind'] for e in core.recent_events(2, match=lambda e: e['kind'].startswith('old'))],
                         ['old.3', 'old.4'])
        # same answer as the forward reader
        self.assertEqual(core.recent_events(None), list(core.read_events()))

    def test_partial_last_line_and_garbage_are_skipped(self):
        self.write_log('events.jsonl', [{'t': time.time(), 'kind': 'a'}])
        with open(os.path.join(self.state, 'events.jsonl'), 'a') as fh:
            fh.write('not json\n{"t": 1, "kind": "half-writ')
        self.assertEqual([e['kind'] for e in core.recent_events(10)], ['a'])

    def test_since_stops_early_but_tolerates_small_disorder(self):
        now = time.time()
        evs = [{'t': now - 10000 + i, 'kind': 'ancient'} for i in range(50)]
        evs += [{'t': now - 30, 'kind': 'b'}, {'t': now - 31, 'kind': 'a'}]   # two writers, 1 s out of order
        self.write_log('events.jsonl', evs)
        self.assertEqual([e['kind'] for e in core.recent_events(None, since=now - 35)], ['b', 'a'])
        self.assertEqual([e['kind'] for e in core.recent_events(None, since=now - 30.5)], ['b'])

    def test_long_lines_across_blocks(self):
        evs = [{'t': time.time(), 'kind': 'k%d' % i, 'msg': 'x' * (5000 + i)} for i in range(40)]
        self.write_log('events.jsonl', evs)
        got = list(core._reverse_lines(os.path.join(self.state, 'events.jsonl'), block=1024))
        self.assertEqual([json.loads(x)['kind'] for x in got], ['k%d' % i for i in reversed(range(40))])


class Liveness(InProcess):
    def test_one_check_per_pid(self):
        calls = []
        with mock.patch.object(procs, 'same_process', lambda p, t: calls.append(p) or True):
            self.write_claims({'t%d' % i: {'by': 'x', 'since': 1, 'until': 9e9, 'pid': 4242, 'pstart': '7',
                                           'paths': ['/p%d' % i]} for i in range(25)})
            self.assertEqual(len(claims.snapshot()), 25)
        self.assertEqual(calls, [4242])

    def test_same_process_linux_reads_stat_once(self):
        if not procs.LINUX:
            self.skipTest('Linux /proc path')
        me = os.getpid()
        tok = procs.start_token(me)
        self.assertTrue(procs.same_process(me, tok))
        self.assertFalse(procs.same_process(me, 'not-' + str(tok)))
        self.assertFalse(procs.same_process(2 ** 22 + 7, tok))
        self.assertTrue(procs.same_process(me, None))

    def test_proc_table_matches_ps_shape(self):
        if not procs.LINUX:
            self.skipTest('Linux /proc path')
        t = procs.process_table()
        me = t[os.getpid()]
        self.assertEqual(me['ppid'], os.getppid())
        self.assertGreater(me['rss_kb'], 1000)
        self.assertTrue(any('python' in a for a in me['argv'][:1]), me['argv'])


class QuietSlots(InProcess):
    def test_polls_that_change_nothing_do_not_write(self):
        writes = []
        real = core.save_json
        with mock.patch.object(core, 'save_json', lambda p, o, durable=True: (writes.append(p), real(p, o, durable))):
            slots._queue('q', lambda q: q.append({'pid': os.getpid(), 'pstart': procs.start_token(os.getpid())}))
            self.assertEqual(len(writes), 1)
            for _ in range(5):
                slots._queue('q', lambda q: None)
            self.assertEqual(len(writes), 1)
        self.assertEqual(len(slots.waiters('q')), 1)

    def test_uncontended_acquire_leaves_empty_queue(self):
        no, fd = slots.acquire('free', 2, 5, 'tester')
        try:
            self.assertEqual(no, 1)
            self.assertEqual(core.load_json(os.path.join(slots.slot_dir('free'), 'queue.json'), []), [])
        finally:
            os.close(fd)

    def test_garbage_queue_file_is_survivable(self):
        d = slots.slot_dir('junk')
        with open(os.path.join(d, 'queue.json'), 'w') as fh:
            fh.write('[1, "x", {"no": "pid"}]')
        self.assertEqual(slots.waiters('junk'), [])
        no, fd = slots.acquire('junk', 1, 5, 'tester')
        os.close(fd)
        self.assertEqual(no, 1)


class WriteLease(InProcess):
    def test_lease_of_a_dead_holder_is_free_at_once(self):
        p = self.spawn(['sleep', '60'])
        ok, _ = regions.write_lease('/f', 'other', wait=0, extra={'pid': p.pid})
        self.assertTrue(ok)
        ok, holder = regions.write_lease('/f', 'me', wait=0)
        self.assertFalse(ok)
        self.assertEqual(holder['me'], 'other')
        p.kill()
        p.wait()
        t = time.time()
        ok, _ = regions.write_lease('/f', 'me', wait=3)
        self.assertTrue(ok)
        self.assertLess(time.time() - t, 1.0)


class StateDir(InProcess):
    def test_cache_follows_env(self):
        a = core.state_dir()
        other = os.path.join(self.tmp, 'other')
        with mock.patch.dict(os.environ, {'AGENTLANES_STATE_DIR': other}):
            self.assertEqual(core.state_dir(), other)
        self.assertEqual(core.state_dir(), a)

    def test_unusable_state_dir_says_what_to_do(self):
        blocker = os.path.join(self.tmp, 'file')
        open(blocker, 'w').close()
        with mock.patch.dict(os.environ, {'AGENTLANES_STATE_DIR': os.path.join(blocker, 'sub')}):
            with self.assertRaises(OSError) as cm:
                core.state_dir()
        self.assertIn('AGENTLANES_STATE_DIR', str(cm.exception))


class Malformed(Base):
    def test_claim_without_owner_still_protects(self):
        f = os.path.join(self.tmp, 'a.py')
        self.write_claims({'t': {'until': 9e9, 'paths': [os.path.realpath(f)]}, 'u': {'by': 'x', 'since': 'yesterday',
                                                                                      'until': 9e9}})
        r = self.ak('who', f)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('HELD by ?', r.stdout)
        self.assertEqual(self.ak('list').returncode, 0)

    def test_jobs_bad_id(self):
        r = self.ak('jobs', 'done', 'abc')
        self.assertEqual(r.returncode, 2)
        self.assertIn('job id must be a number', r.stderr)
        self.assertNotIn('Traceback', r.stderr)


if __name__ == '__main__':
    unittest.main()
