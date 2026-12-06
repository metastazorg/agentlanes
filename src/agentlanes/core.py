"""Shared plumbing: state directory, file locks, JSON files, the event log, notify hook, durations."""
import contextlib
import fcntl
import json
import os
import re
import time

from . import ENV, NAME, PROJECT_MARKER

DEFAULT_NOTIFY_KINDS = ('claim.conflict', 'claim.blocked', 'claim.reap', 'slot.stale', 'slot.timeout', 'slot.oom',
                        'job.requeue')


def env(key, default=None):
    return os.environ.get('%s_%s' % (ENV, key), default)


_STATE_CACHE = {}


def state_dir():
    """--state-dir / $AGENTLANES_STATE_DIR > nearest .agentlanes/ above cwd > $XDG_STATE_HOME/agentlanes.

    Resolved once per (setting, cwd) in a process: the hook and the MCP server call this many times per request."""
    d = env('STATE_DIR')
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None
    key = (d, cwd, os.environ.get('XDG_STATE_HOME'))
    hit = _STATE_CACHE.get(key)
    if hit and os.path.isdir(hit):
        return hit
    if not d and cwd:
        cur = cwd
        while True:
            if os.path.isdir(os.path.join(cur, PROJECT_MARKER)):
                d = os.path.join(cur, PROJECT_MARKER)
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    if not d:
        base = os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state')
        d = os.path.join(base, NAME)
    d = os.path.abspath(os.path.expanduser(d))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        raise OSError(e.errno, '%s state directory %s cannot be created: %s (set %s_STATE_DIR or --state-dir to a '
                      'writable local directory)' % (NAME, d, e.strerror, ENV)) from None
    _STATE_CACHE[key] = d
    return d


def path(*parts):
    p = os.path.join(state_dir(), *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


@contextlib.contextmanager
def locked(target):
    """Exclusive flock on TARGET.lock for the duration of the block (data files are replaced atomically)."""
    with open(target + '.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def load_json(p, default):
    try:
        with open(p, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(p, obj, durable=True):
    """Atomic replace. DURABLE=False skips the fsync for short-lived records (slot queue, holder records, write
    leases) whose loss on power failure only means "nobody is waiting / holding"; claims and jobs stay durable."""
    tmp = '%s.%d.tmp' % (p, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=None if not durable else 1)
        if durable:
            fh.flush()
            os.fsync(fh.fileno())
    os.replace(tmp, p)


def config():
    c = load_json(os.path.join(state_dir(), 'config.json'), {})
    return c if isinstance(c, dict) else {}


def parse_age(s):
    """'90m' / '2h' / '1d' / '300' (seconds) -> seconds."""
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([smhd]?)', str(s).strip())
    if not m:
        raise ValueError('bad duration: %s' % s)
    return float(m.group(1)) * {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2)]


def hm(t):
    return time.strftime('%H:%M:%S', time.localtime(t))


def dur(s):
    if s is None:
        return '-'
    s = int(s)
    if s < 60:
        return '%ds' % s
    if s < 3600:
        return '%dm' % (s // 60)
    if s < 86400:
        return '%dh%02d' % (s // 3600, s % 3600 // 60)
    return '%dd%02dh' % (s // 86400, s % 86400 // 3600)


# ------------------------------------------------------------------ event log

def events_file():
    return path('events.jsonl')


def emit(kind, **fields):
    """Append one event to the log. Never raises: coordination must not break the caller. Returns the record or None."""
    try:
        rec = {'t': round(time.time(), 3), 'kind': str(kind)}
        rec.update({k: v for k, v in fields.items() if v is not None and v != ''})
        line = json.dumps(rec, ensure_ascii=False, default=str) + '\n'
        ev = events_file()
        max_bytes = int(env('EVENTS_MAX_BYTES', 4 << 20))
        with locked(ev):
            try:
                if os.path.getsize(ev) > max_bytes:
                    os.replace(ev, ev + '.1')
            except OSError:
                pass
            with open(ev, 'a', encoding='utf-8') as fh:
                fh.write(line)
        _notify(rec)
        return rec
    except Exception:
        return None


def _notify(rec):
    """Run the user's notify command (event JSON on stdin) for selected kinds. Fire and forget."""
    cmd = env('NOTIFY_CMD')
    cfg = {} if cmd and env('NOTIFY_KINDS') else config()
    cmd = cmd or cfg.get('notify_cmd')
    if not cmd:
        return
    kinds = env('NOTIFY_KINDS')
    kinds = kinds.split(',') if kinds else cfg.get('notify_kinds', DEFAULT_NOTIFY_KINDS)
    if not any(rec['kind'].startswith(k.strip()) for k in kinds if k.strip()):
        return
    try:
        import subprocess      # only when a notify command is configured: keeps the hook's start-up small
        p = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        p.stdin.write(json.dumps(rec, ensure_ascii=False).encode())
        p.stdin.close()
    except Exception:
        pass


def read_events(since=None, kind=None, by=None, contains=None):
    """Events oldest first (rotated file, then the current one). CONTAINS: skip lines without this text before
    parsing them (e.g. '"path": ' for blame)."""
    ev = events_file()
    for p in (ev + '.1', ev):
        try:
            fh = open(p, encoding='utf-8')
        except OSError:
            continue
        with fh:
            for line in fh:
                if contains and contains not in line:
                    continue
                if since and _line_t(line) < since - CLOCK_SLACK:
                    continue          # cheap skip of old lines without a full JSON parse
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if since and e.get('t', 0) < since:
                    continue
                if kind and not str(e.get('kind', '')).startswith(kind):
                    continue
                if by and e.get('by') != by:
                    continue
                yield e


# Events are appended in time order, but `t` is taken just before the log lock, so two writers can land a few
# milliseconds out of order. Readers that stop at the first old event keep scanning this much further back.
CLOCK_SLACK = 60.0
_T_RE = re.compile(r'^\{"t": ([0-9.]+)')


def _line_t(line):
    """The time stamp of an event line without parsing it (emit always writes "t" first); 0 if unknown."""
    m = _T_RE.match(line)
    try:
        return float(m.group(1)) if m else 0.0
    except ValueError:
        return 0.0


def _reverse_lines(p, block=1 << 16):
    """Complete lines of file P, last line first, reading backwards in blocks (a partial last line is skipped)."""
    try:
        fh = open(p, 'rb')
    except OSError:
        return
    with fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        rest = b''
        first = True
        while pos > 0:
            n = min(block, pos)
            pos -= n
            fh.seek(pos)
            buf = fh.read(n) + rest
            parts = buf.split(b'\n')
            rest = parts[0]
            tail = parts[1:]
            if first:
                first = False
                tail = tail[:-1]      # text after the last newline: a write in progress (or empty)
            for raw in reversed(tail):
                if raw:
                    yield raw.decode('utf-8', 'replace')
        if rest and not first:
            yield rest.decode('utf-8', 'replace')


def recent_events(n=None, since=None, match=None):
    """The last N events (oldest first) that MATCH and are not older than SINCE. Reads the log backwards and stops
    early, so the cost depends on N, not on the size of the log (status, board, `events tail`)."""
    ev = events_file()
    out = []
    for p in (ev, ev + '.1'):
        for line in _reverse_lines(p):
            if since:
                t = _line_t(line)
                if t and t < since - CLOCK_SLACK:
                    return out[::-1]
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or (since and e.get('t', 0) < since):
                continue
            if match and not match(e):
                continue
            out.append(e)
            if n is not None and len(out) >= n:
                return out[::-1]
    return out[::-1]


def fmt_event(e):
    t = time.strftime('%m-%d %H:%M:%S', time.localtime(e.get('t', 0)))
    extra = {k: v for k, v in e.items() if k not in ('t', 'kind', 'by', 'topic', 'msg')}
    s = '%s %-16s %-14s' % (t, e.get('kind', ''), str(e.get('by', '-'))[:14])
    if e.get('topic'):
        s += ' [%s]' % e['topic']
    if e.get('msg'):
        s += ' ' + str(e['msg'])
    if extra:
        s += ' ' + ' '.join('%s=%s' % kv for kv in extra.items())
    return s
