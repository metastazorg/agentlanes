"""Several agents on the same file: region claims, line-level hook checks, write lease, re-anchoring.
    python3 -m unittest tests.test_same_file -v
"""
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentlanes import regions as R  # noqa: E402

from test_agentlanes import Base  # noqa: E402

PY = '''import os


def login(user, pw):
    if not user:
        return False
    return check(user, pw)


class Auth:
    def logout(self, user):
        self.sessions.pop(user, None)
        return True

    def refresh(self, token):
        return token


def check(user, pw):
    return pw == "secret"
'''

JS = '''export function login(user) {
  if (!user) { return false; }
  return true;
}

class Auth {
  logout(user) {
    return "}";
  }
}

const x = 1;
'''


class Pure(unittest.TestCase):
    def test_parse_spec(self):
        self.assertEqual(R.parse_spec('src/a.py#L4-9'), ('src/a.py', None, (4, 9)))
        self.assertEqual(R.parse_spec('src/a.py#L4'), ('src/a.py', None, (4, 4)))
        self.assertEqual(R.parse_spec('src/a.py#L4-L9'), ('src/a.py', None, (4, 9)))
        self.assertEqual(R.parse_spec('src/a.py::Auth.logout'), ('src/a.py', 'Auth.logout', None))
        self.assertEqual(R.parse_spec('notes#1.txt'), ('notes#1.txt', None, None))     # not a region
        self.assertFalse(R.is_region('dir/file.py'))
        with self.assertRaises(R.SpecError):
            R.parse_spec('a.py#L9-4')

    def test_python_symbols(self):
        self.assertEqual(R.find_symbol('a.py', PY, 'login'), (4, 7))
        self.assertEqual(R.find_symbol('a.py', PY, 'Auth'), (10, 16))
        self.assertEqual(R.find_symbol('a.py', PY, 'Auth.logout'), (11, 13))
        self.assertEqual(R.find_symbol('a.py', PY, 'refresh'), (15, 16))          # unique suffix
        self.assertIsNone(R.find_symbol('a.py', PY, 'nope'))
        self.assertIsNone(R.find_symbol('a.py', PY + 'def (:\n', 'login'))         # does not parse

    def test_brace_symbols(self):
        self.assertEqual(R.find_symbol('a.js', JS, 'login'), (1, 4))
        self.assertEqual(R.find_symbol('a.js', JS, 'Auth'), (6, 10))
        self.assertEqual(R.find_symbol('a.js', JS, 'logout'), (7, 9))             # "}" inside a string ignored

    def test_map_range_follows_inserts_and_deletes(self):
        old = R.lines_of(PY)
        new = R.lines_of('import sys\n' + PY.replace('    if not user:\n        return False\n',
                                                     '    if not user:\n        log()\n        return False\n'))
        ops = R.opcodes(old, new)
        self.assertEqual(R.map_range(ops, 4, 7), (5, 9))      # moved down 1, grew 1
        self.assertEqual(R.map_range(ops, 11, 13), (13, 15))
        gone = R.lines_of(PY.replace('    def refresh(self, token):\n        return token\n', ''))
        s, e = R.map_range(R.opcodes(old, gone), 15, 16)
        self.assertLess(e, s)                                  # deleted entirely -> empty region

    def test_edit_changes(self):
        ch, new = R.edit_changes('Edit', {'old_string': '        return False', 'new_string': '        return None'}, PY)
        self.assertEqual(ch, [(6, 6)])
        self.assertIn('return None', new)
        # unchanged context lines inside old_string are not counted as changed
        ch, _ = R.edit_changes('Edit', {'old_string': 'def check(user, pw):\n    return pw == "secret"',
                                        'new_string': 'def check(user, pw):\n    return pw == "s3cret"'}, PY)
        self.assertEqual(ch, [(20, 20)])
        ch, _ = R.edit_changes('Edit', {'old_string': 'not there', 'new_string': 'x'}, PY)
        self.assertEqual(ch, [])                                # tool will fail by itself
        ch, _ = R.edit_changes('Write', {'content': PY.replace('return token', 'return token.strip()')}, PY)
        self.assertEqual(ch, [(16, 16)])
        ch, _ = R.edit_changes('MultiEdit', {'edits': [{'old_string': 'import os', 'new_string': 'import os, re'},
                                                       {'old_string': 'return True', 'new_string': 'return 1'}]}, PY)
        self.assertEqual(ch, [(1, 1), (13, 13)])
        self.assertEqual(R.edit_changes('NotebookEdit', {}, PY), (None, None))

    def test_hits(self):
        self.assertTrue(R.hits((5, 5), (4, 7)))
        self.assertFalse(R.hits((8, 9), (4, 7)))
        self.assertTrue(R.hits((5, 4), (4, 7)))      # insertion before line 5: inside 4..7
        self.assertFalse(R.hits((4, 3), (4, 7)))     # insertion before the first line: outside
        self.assertFalse(R.hits((8, 7), (4, 7)))     # insertion right after the last line: outside


class SameFile(Base):
    def setUp(self):
        super().setUp()
        self.f = os.path.join(os.path.realpath(self.tmp), 'auth.py')
        with open(self.f, 'w') as fh:
            fh.write(PY)
        self.a, self.b = self.spawn(['sleep', '120']), self.spawn(['sleep', '120'])

    def as_(self, who):
        pid = (self.a if who == 'alice' else self.b).pid
        return self.env_for(AGENTLANES_AGENT=who, AGENTLANES_AGENT_PID=pid)

    def claim(self, who, topic, *specs, ok=True):
        args = ['claim', topic, '--pid', 'self']
        for s in specs:
            args += ['--path', s]
        r = self.ak(*args, env=self.as_(who))
        if ok is not None:
            self.assertEqual(r.returncode, 0 if ok else 1, r.stdout + r.stderr)
        return r

    def hook(self, who, tool='Edit', event='PreToolUse', env=None, **ti):
        ti.setdefault('file_path', self.f)
        inp = json.dumps({'session_id': 'sess-' + who, 'hook_event_name': event, 'tool_name': tool, 'tool_input': ti})
        r = self.ak('hook', 'claude-code', inp=inp, env=dict(self.as_(who), **(env or {})))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def edit(self, who, old, new, check=True):
        """What Claude Code does: PreToolUse, then (if allowed) the replacement on fresh content, then PostToolUse."""
        d = self.hook(who, old_string=old, new_string=new)
        if d:
            return d
        with open(self.f) as fh:
            s = fh.read()
        if check:
            self.assertIn(old, s)
        with open(self.f, 'w') as fh:
            fh.write(s.replace(old, new, 1))
        return self.hook(who, event='PostToolUse', old_string=old, new_string=new)

    def regions_of(self, topic):
        return self.read_claims()[topic]['regions']

    def test_disjoint_regions_coexist_overlapping_refused(self):
        self.claim('alice', 'login', self.f + '::login')
        self.claim('bob', 'logout', self.f + '::Auth.logout')                    # same file, other lines: fine
        r = self.claim('bob', 'more', self.f + '#L6-8', ok=False)                # overlaps alice's login()
        self.assertIn('PATH HELD by alice', r.stdout)
        r = self.claim('bob', 'whole', self.f, ok=False)                         # whole file vs a region
        self.assertIn('PATH HELD by alice', r.stdout)
        self.assertEqual(self.claim('bob', 'shared', self.f, '--share', ok=None).returncode, 2)  # --share is a flag
        r = self.ak('claim', 'whole', '--paths', self.f, '--share', env=self.as_('bob'))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.regions_of('login')[0]['lines'], [4, 7])
        r = self.ak('list')
        self.assertIn('auth.py::login (L4-7)', r.stdout)

    def test_region_vs_whole_file_claim(self):
        self.claim('alice', 'all', self.f)
        r = self.claim('bob', 'logout', self.f + '::Auth.logout', ok=False)
        self.assertIn('PATH HELD by alice', r.stdout)

    def test_bad_specs(self):
        r = self.claim('alice', 'x', self.f + '::nope', ok=None)
        self.assertEqual(r.returncode, 2)
        self.assertIn('no single definition named nope', r.stdout)
        r = self.claim('alice', 'x', os.path.join(self.tmp, 'missing.py') + '#L1-3', ok=None)
        self.assertEqual(r.returncode, 2)
        r = self.claim('alice', 'x', self.f + '#L500-501', ok=None)
        self.assertEqual(r.returncode, 2)

    def test_hook_allows_own_and_free_lines_denies_others(self):
        self.claim('alice', 'login', self.f + '::login')
        self.claim('bob', 'logout', self.f + '::Auth.logout')
        d = self.edit('bob', '        return False', '        return None')       # inside alice's login()
        self.assertEqual(d['hookSpecificOutput']['permissionDecision'], 'deny')
        msg = d['hookSpecificOutput']['permissionDecisionReason']
        self.assertIn('held by alice', msg)
        self.assertIn('line 6', msg)
        self.assertIsNone(self.edit('alice', '        return False', '        return None'))   # her own
        self.assertIsNone(self.edit('bob', '        return True', '        return 1'))          # his own
        self.assertIsNone(self.edit('bob', 'import os', 'import os\nimport hmac'))             # unclaimed line
        with open(self.f) as fh:
            s = fh.read()
        self.assertIn('return None', s)
        self.assertIn('return 1', s)
        self.assertIn('import hmac', s)
        blocked = self.events('claim.blocked')
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]['by'], 'bob')
        self.assertEqual(blocked[0]['holder'], 'alice')
        r = self.ak('blame', self.f)
        self.assertIn('BLOCKED', r.stdout)
        self.assertIn('lines 6', r.stdout)

    def test_regions_follow_the_code(self):
        self.claim('alice', 'login', self.f + '::login')
        self.claim('bob', 'tail', self.f + '#L19-20')                            # check(), as raw lines
        self.assertIsNone(self.edit('alice', 'import os', 'import os\nimport re\nimport hmac\n'))
        self.assertIsNone(self.edit('alice', '    return check(user, pw)',
                                    '    ok = check(user, pw)\n    log(ok)\n    return ok'))
        self.assertEqual(self.regions_of('login')[0]['lines'], [7, 12])          # moved 3, grew 2
        self.assertEqual(self.regions_of('tail')[0]['lines'], [24, 25])          # line region carried by the diff
        d = self.edit('alice', 'return pw == "secret"', 'return pw == "x"')      # bob's lines, wherever they are now
        self.assertEqual(d['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_first_line_region_follows_changes_made_outside_the_hook(self):
        self.claim('bob', 'tail', self.f + '#L19-20')                # the only region on the file: no hook ran yet
        with open(self.f) as fh:
            s = fh.read()
        with open(self.f, 'w') as fh:                                # e.g. a formatter or `sed` adds lines on top
            fh.write('# header\n# more\n' + s)
        r = self.ak('who', self.f)
        self.assertIn('auth.py#L21-22', r.stdout)

    def test_line_region_grows_with_holders_edit(self):
        self.claim('bob', 'tail', self.f + '#L19-20')
        self.claim('alice', 'login', self.f + '::login')
        self.assertIsNone(self.edit('bob', '    return pw == "secret"\n',
                                    '    return pw == "secret"\n\n\ndef extra():\n    return 2\n'))
        self.assertEqual(self.regions_of('tail')[0]['lines'], [19, 24])

    def test_stale_write_that_drops_others_change_is_denied(self):
        self.claim('alice', 'login', self.f + '::login')
        self.claim('bob', 'logout', self.f + '::Auth.logout')
        stale = PY                                                                 # alice's view before bob's edit
        self.assertIsNone(self.edit('bob', '        return True', '        log(user)\n        return True'))
        d = self.hook('alice', tool='Write', content=stale.replace('return False', 'return None'))
        self.assertEqual(d['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIn('held by bob', d['hookSpecificOutput']['permissionDecisionReason'])
        with open(self.f) as fh:
            fresh = fh.read()
        self.assertIsNone(self.hook('alice', tool='Write', content=fresh.replace('return False', 'return None')))

    def test_tools_that_cannot_be_checked_per_line(self):
        self.claim('alice', 'login', self.f + '::login')
        d = self.hook('bob', tool='NotebookEdit', new_source='x')
        self.assertEqual(d['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIn('cannot be checked line by line', d['hookSpecificOutput']['permissionDecisionReason'])

    def test_codex_patch_on_shared_file_denied_with_reason(self):
        self.claim('alice', 'login', self.f + '::login')
        patch = '*** Begin Patch\n*** Update File: %s\n@@\n-import os\n+import re\n*** End Patch\n' % self.f
        inp = json.dumps({'hook_event_name': 'PreToolUse', 'tool_name': 'apply_patch', 'cwd': self.tmp,
                          'tool_input': {'command': patch}})
        r = self.ak('hook', 'codex', inp=inp, env=self.as_('bob'))
        self.assertIn('deny', r.stdout)
        self.assertIn('Edit tool', r.stdout)

    def test_write_lease_serialises_edits(self):
        self.claim('alice', 'login', self.f + '::login')
        self.claim('bob', 'logout', self.f + '::Auth.logout')
        self.assertIsNone(self.hook('alice', old_string='import os', new_string='import re'))   # alice holds lease
        t = time.time()
        d = self.hook('bob', old_string='        return True', new_string='        return 1',
                      env={'AGENTLANES_EDIT_WAIT': '1'})
        self.assertGreaterEqual(time.time() - t, 0.9)
        self.assertEqual(d['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIn('being written by another agent right now (alice)', d['hookSpecificOutput']['permissionDecisionReason'])
        # PostToolUse ends the lease; while waiting, bob gets it as soon as alice's Post runs
        done = []
        th = threading.Thread(target=lambda: done.append(self.hook('bob', old_string='        return True',
                                                                   new_string='        return 1')))
        th.start()
        time.sleep(0.5)
        self.assertEqual(done, [])
        self.hook('alice', event='PostToolUse', old_string='import os', new_string='import re')
        th.join(10)
        self.assertEqual(done, [None])

    def test_post_reports_a_clobbered_region(self):
        self.claim('alice', 'login', self.f + '::login')
        self.assertIsNone(self.hook('bob', old_string='import os', new_string='import re'))
        with open(self.f) as fh:                         # what a buggy tool might do: also touch alice's lines
            s = fh.read()
        with open(self.f, 'w') as fh:
            fh.write(s.replace('import os', 'import re').replace('return False', 'return 0'))
        d = self.hook('bob', event='PostToolUse', old_string='import os', new_string='import re')
        self.assertEqual(d['decision'], 'block')
        self.assertIn('login', d['reason'])
        ev = self.events('region.clobbered')
        self.assertEqual((ev[0]['by'], ev[0]['holder']), ('bob', 'alice'))

    def test_who_reports_regions(self):
        self.claim('alice', 'login', self.f + '::login')
        r = self.ak('who', self.f)
        self.assertEqual(r.returncode, 1)
        self.assertIn('auth.py::login (L4-7)', r.stdout)
        self.assertIn('other lines', r.stdout)
        self.assertEqual(self.ak('who', self.f + '::check').returncode, 0)
        self.assertEqual(self.ak('who', self.f + '#L5').returncode, 1)

    def test_region_claim_ends_with_holder(self):
        self.claim('alice', 'login', self.f + '::login')
        self.a.kill()
        self.a.wait()
        self.assertIsNone(self.edit('bob', '        return False', '        return None'))

    def test_run_makes_region_file_writable(self):
        self.claim('alice', 'login', self.f + '::login')
        r = self.ak('run', '--by', 'alice', '--dry-run', '--', 'true')
        self.assertIn(self.f, r.stdout + r.stderr)

    def test_mcp_claim_with_region(self):
        msgs = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                 'params': {'name': 'claim', 'arguments': {'topic': 'login', 'paths': [self.f + '::login']}}},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                 'params': {'name': 'who', 'arguments': {'paths': [self.f + '::check']}}}]
        r = self.ak('mcp', inp=''.join(json.dumps(m) + '\n' for m in msgs), env=self.as_('alice'))
        out = [json.loads(l) for l in r.stdout.splitlines()]
        self.assertIn('region', out[1]['result']['content'][0]['text'])
        self.assertIn('free', out[2]['result']['content'][0]['text'])


if __name__ == '__main__':
    unittest.main()
