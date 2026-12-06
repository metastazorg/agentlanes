"""board: the page and the JSON state endpoint, served on localhost."""
import json
import os
import socket
import sys
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from test_agentlanes import CLI, Base  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def loopback_works():
    """Some sandboxes and firewalls drop TCP to 127.0.0.1; the HTTP test cannot run there."""
    srv = socket.socket()
    try:
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        c = socket.create_connection(srv.getsockname(), timeout=2)
        c.close()
        return True
    except OSError:
        return False
    finally:
        srv.close()


class BoardState(Base):
    """The JSON the page shows, built in-process (no socket needed)."""

    def test_state_json(self):
        self.ak('claim', 'ui', '--desc', 'redesign')
        self.ak('jobs', 'add', 'write docs')
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'src'))
        from agentlanes import board
        old = {k: os.environ.get(k) for k in ('AGENTLANES_STATE_DIR', 'AGENTLANES_AGENT')}
        os.environ.update(AGENTLANES_STATE_DIR=self.state, AGENTLANES_AGENT='tester')
        try:
            st = json.loads(json.dumps(board.state(), default=str))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertIn('ui', st['claims'])
        self.assertEqual(st['jobs'][0]['title'], 'write docs')
        self.assertTrue(any(e['kind'] == 'claim.add' for e in st['events']))
        self.assertIn('lanes', st)


@unittest.skipUnless(loopback_works(), 'TCP to 127.0.0.1 is blocked here (sandbox or firewall)')
class Board(Base):
    def test_page_and_state(self):
        self.ak('claim', 'ui', '--desc', 'redesign')
        self.ak('jobs', 'add', 'write docs')
        port = free_port()
        self.spawn(CLI + ['board', '--port', str(port)])
        url = 'http://127.0.0.1:%d/' % port
        for _ in range(50):
            try:
                page = urllib.request.urlopen(url, timeout=2).read().decode()
                break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail('board did not start')
        self.assertIn('agentlanes board', page)
        st = json.loads(urllib.request.urlopen(url + 'api/state', timeout=5).read())
        self.assertIn('ui', st['claims'])
        self.assertIn('lanes', st)
        self.assertIn('id="lanes"', page)
        self.assertEqual(st['jobs'][0]['title'], 'write docs')
        self.assertTrue(any(e['kind'] == 'claim.add' for e in st['events']))
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(url + '../etc/passwd', timeout=5)
        self.assertEqual(cm.exception.code, 404)


if __name__ == '__main__':
    unittest.main()
