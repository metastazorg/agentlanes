"""0.4.0 features: `why` (why an edit is refused and what to do) and handoff notes (`release --note`)."""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_agentlanes import Base  # noqa: E402
from test_mcp import rpc, tool  # noqa: E402

SRC = 'def a():\n    return 1\n\n\ndef b():\n    return 2\n'


class Agents(Base):
    def setUp(self):
        super().setUp()
        self.f = os.path.join(self.tmp, 'x.py')
        with open(self.f, 'w') as fh:
            fh.write(SRC)
        self.f = os.path.realpath(self.f)
        self.holder = self.spawn(['sleep', '120'])

    def as_(self, who, *args, pid=None):
        pid = pid or (self.holder.pid if who == 'alice' else os.getpid())
        return self.ak(*args, env=self.env_for(AGENTLANES_AGENT=who, AGENTLANES_AGENT_PID=pid))

    def hook(self, who, old, new):
        data = {'hook_event_name': 'PreToolUse', 'tool_name': 'Edit', 'session_id': 'sid-' + who,
                'tool_input': {'file_path': self.f, 'old_string': old, 'new_string': new}}
        r = self.ak('hook', 'claude-code', inp=json.dumps(data),
                    env=self.env_for(AGENTLANES_AGENT=who, AGENTLANES_AGENT_PID=os.getpid()))
        return r.stdout


class Why(Agents):
    def test_free(self):
        r = self.as_('bob', 'why', self.f)
        self.assertEqual(r.returncode, 0)
        self.assertIn('FREE: nobody holds', r.stdout)

    def test_whole_file_claim_with_lease_history_and_refusal(self):
        # alice's history: two earlier claims held ~1 s each
        for i in range(2):
            self.as_('alice', 'claim', 'old%d' % i, '--paths', os.path.join(self.tmp, 'o%d' % i))
            time.sleep(1.1)
            self.as_('alice', 'release', 'old%d' % i)
        self.assertEqual(self.as_('alice', 'claim', 'login', '--paths', self.f, '--pid', str(self.holder.pid),
                                  '--desc', 'token refresh').returncode, 0)
        self.assertIn('deny', self.hook('bob', '    return 2', '    return 3'))
        r = self.as_('bob', 'why', self.f)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn('BLOCKED: %s is held by alice' % self.f, out)
        self.assertIn('claim "login" by alice: token refresh', out)
        self.assertIn('when process %d exits' % self.holder.pid, out)
        self.assertIn('alice keeps a claim 1s (median of 2 releases', out)
        self.assertIn('bob was refused: Edit', out)
        self.assertIn('events wait --kind claim.done --topic login', out)
        # the holder sees it as its own
        r = self.as_('alice', 'why', self.f)
        self.assertEqual(r.returncode, 0)
        self.assertIn('YOURS', r.stdout)

    def test_directory_claim(self):
        self.as_('alice', 'claim', 'all', '--paths', self.tmp)
        r = self.as_('bob', 'why', self.f)
        self.assertEqual(r.returncode, 1)
        self.assertIn('directory claim on %s' % os.path.realpath(self.tmp), r.stdout)

    def test_regions_lines_and_json(self):
        self.assertEqual(self.as_('alice', 'claim', 'fa', '--path', self.f + '::a').returncode, 0)
        r = self.as_('bob', 'why', self.f)
        self.assertEqual(r.returncode, 1)
        self.assertIn('region %s::a (L1-2)' % self.f, r.stdout)
        self.assertIn('lines outside the held regions are free', r.stdout)
        r = self.as_('bob', 'why', self.f + '::b')           # the other function is free
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('FREE', r.stdout)
        self.assertIn('lines 5-6', r.stdout)
        r = self.as_('bob', 'why', '--json', self.f + '#L2')
        self.assertEqual(r.returncode, 1)
        d = json.loads(r.stdout)
        self.assertEqual(d['lines'], [2, 2])
        self.assertEqual([h['topic'] for h in d['holders']], ['fa'])
        self.assertFalse(d['holders'][0]['mine'])
        r = self.as_('bob', 'why', self.f + '::nope')
        self.assertEqual(r.returncode, 2)
        self.assertIn('no single definition named nope', r.stdout)

    def test_hook_deny_points_to_why(self):
        self.as_('alice', 'claim', 'login', '--paths', self.f)
        out = json.loads(self.hook('bob', '    return 2', '    return 3'))
        reason = out['hookSpecificOutput']['permissionDecisionReason']
        self.assertIn('why %s' % self.f, reason)
        self.assertIn('events wait --kind claim.done --topic login', reason)


class Notes(Agents):
    def test_note_reaches_next_claim_who_why(self):
        self.as_('alice', 'claim', 'login', '--paths', self.f)
        r = self.as_('alice', 'release', 'login', '--note', 'refresh works;  test_x is flaky,\n do not touch a()')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('handoff note left on %s' % self.f, r.stdout)
        note = 'refresh works; test_x is flaky, do not touch a()'
        r = self.as_('bob', 'claim', 'next', '--path', self.f + '::b')       # a region of the same file
        self.assertIn('handoff note from alice (claim "login"', r.stdout)
        self.assertIn(note, r.stdout)
        self.assertIn(note, self.as_('carol', 'who', self.f).stdout)
        self.assertIn(note, self.as_('carol', 'why', self.f).stdout)
        self.assertIn(note, self.as_('carol', 'notes', self.f).stdout)
        self.assertIn('no handoff notes on', self.as_('carol', 'notes', os.path.join(self.tmp, 'other.py')).stdout)
        done = [e for e in self.events('claim.done') if e['topic'] == 'login']
        self.assertEqual(done[0]['note'], note)

    def test_newer_note_replaces_older_and_old_notes_expire(self):
        for text in ('first', 'second'):
            self.as_('alice', 'claim', 'login', '--paths', self.f)
            self.as_('alice', 'release', 'login', '--note', text)
        r = self.as_('bob', 'notes', '--json')
        self.assertEqual([n['note'] for n in json.loads(r.stdout)], ['second'])
        r = self.ak('notes', env=self.env_for(AGENTLANES_NOTE_DAYS='0'))
        self.assertIn('no handoff notes', r.stdout)

    def test_note_without_paths_and_refused_release(self):
        self.as_('alice', 'claim', 'idea')
        r = self.as_('alice', 'release', 'idea', '--note', 'n')
        self.assertIn('event log only', r.stdout)
        self.as_('alice', 'claim', 'login', '--paths', self.f)
        r = self.as_('bob', 'release', 'login', '--note', 'mine now')
        self.assertEqual(r.returncode, 1)
        self.assertIn('not held by you: login is held by alice', r.stdout)
        self.assertIn('no handoff notes', self.as_('bob', 'notes').stdout)
        r = self.as_('bob', 'release', 'nothing')
        self.assertIn('not held: no live claim named nothing', r.stdout)

    def test_mcp_release_note_and_why_tool(self):
        env = self.env_for(AGENTLANES_AGENT='alice')
        r = self.ak('mcp', env=env, inp=rpc(tool(1, 'claim', topic='t', paths=[self.f]),
                                             tool(2, 'release', topic='t', note='half done: b() missing tests')))
        out = {m['id']: m for m in map(json.loads, r.stdout.splitlines())}
        self.assertIn('handoff note left', out[2]['result']['content'][0]['text'])
        r = self.ak('mcp', env=self.env_for(AGENTLANES_AGENT='bob'),
                    inp=rpc(tool(1, 'why', path=self.f), tool(2, 'why', path=1)))
        out = {m['id']: m for m in map(json.loads, r.stdout.splitlines())}
        self.assertIn('half done: b() missing tests', out[1]['result']['content'][0]['text'])
        self.assertFalse(out[1]['result']['isError'])
        self.assertTrue(out[2]['result']['isError'])


if __name__ == '__main__':
    unittest.main()
