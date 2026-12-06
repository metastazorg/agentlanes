"""Claims: named work leases with optional path guards.

A claim says "agent X is working on TOPIC (and these paths) until T". With --pid it is a lease: it disappears
as soon as that process exits, so a crashed agent never blocks the others. Overlapping path claims are refused
unless --share is given. State: <state>/claims.json, guarded by flock; every change goes to the event log.

A path may also name part of a file (`a.py#L40-90`, `a.py::login`): a region claim. Region claims on the same
file only conflict when their lines overlap, so several agents can work in one file at once (see regions.py).
They are stored under the claim's `regions`, not `paths`, so a whole-path check never mistakes them for the file.
"""
import json
import os
import time

from . import core, procs, regions


def claims_file():
    return core.path('claims.json')


def norm(p):
    return os.path.realpath(os.path.expanduser(p.strip())).rstrip('/') or '/'


def overlaps(a, b):
    return a == b or a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')


def _dead(c, alive=procs.same_process):
    return bool(c.get('pid')) and not alive(c['pid'], c.get('pstart'))


def _num(x, default):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else default


def _clean(c, now):
    """A hand-edited or truncated record must not crash every command: fill in what the code relies on.
    (A record without an owner still protects its paths, as held by '?'.)"""
    if isinstance(c.get('by'), str) and isinstance(c.get('since'), (int, float)) and \
            isinstance(c.get('until'), (int, float)):
        return c
    c = dict(c)
    c['by'] = c['by'] if isinstance(c.get('by'), str) and c['by'] else '?'
    c['until'] = _num(c.get('until'), 0)
    c['since'] = _num(c.get('since'), min(now, c['until']))
    return c


def _split(d):
    now = time.time()
    live, dropped = {}, {}
    alive = procs.Liveness()          # one liveness check per lease pid, however many claims share it
    for k, c in d.items():
        if not isinstance(c, dict):
            continue
        c = _clean(c, now)
        if c['until'] <= now:
            dropped[k] = (c, 'expire')
        elif _dead(c, alive):
            dropped[k] = (c, 'reap')
        else:
            live[k] = c
    return live, dropped


class Store:
    """with Store() as s: s.claims is the live dict; changes are saved and events emitted on exit."""

    def __enter__(self):
        self.file = claims_file()
        self._lock = core.locked(self.file)
        self._lock.__enter__()
        raw = core.load_json(self.file, {})
        self.claims, self.dropped = _split(raw if isinstance(raw, dict) else {})
        self.changed = bool(self.dropped)
        self.events = [('claim.' + why, dict(by=c.get('by'), topic=k, msg=c.get('desc', '')[:120], pid=c.get('pid')))
                       for k, (c, why) in self.dropped.items()]
        return self

    def __exit__(self, *exc):
        try:
            if self.changed and exc[0] is None:
                core.save_json(self.file, self.claims)
        finally:
            self._lock.__exit__(*exc)
        for kind, kw in self.events:
            core.emit(kind, **kw)
        return False


def snapshot():
    """Live claims without taking the lock for long (read-only helpers: status, hook, agents)."""
    with Store() as s:
        return dict(s.claims)


def holders_of(path, claims=None):
    """Whole-path claims covering PATH (a file, dir or region spec): [(topic, claim, held path)]."""
    p = norm(regions.parse_spec(path)[0]) if regions.is_region(path) else norm(path)
    claims = snapshot() if claims is None else claims
    return [(k, c, q) for k, c in claims.items() for q in c.get('paths', []) if overlaps(p, q)]


def region_holders(path, lines=None, claims=None):
    """Region claims on files at or under PATH, re-anchored to the current content: [(topic, claim, region)].
    With LINES (first, last) only regions overlapping those lines."""
    p = norm(path)
    with Store() as s:
        files = {r['path'] for c in s.claims.values() for r in c.get('regions', []) if overlaps(r['path'], p)}
        for f in files:
            if regions.reanchor(s.claims, f):
                s.changed = True
        out = [(k, c, dict(r)) for k, c in s.claims.items() for r in c.get('regions', []) if overlaps(r['path'], p)]
    if lines:
        out = [x for x in out if regions.hits(lines, x[2]['lines'])]
    return out


def make_regions(specs, out):
    """Region specs -> stored regions [{'path','spec','sym','lines'}], or None after printing an error."""
    res = []
    for spec in specs:
        try:
            path, sym, lines = regions.parse_spec(spec)
        except regions.SpecError as e:
            out(str(e))
            return None
        path = norm(path)
        text = regions.read(path)
        if text is None:
            out('a region claim needs an existing file: %s' % path)
            return None
        if sym:
            lines = regions.find_symbol(path, text, sym)
            if not lines:
                out('no single definition named %s in %s. New code needs no claim (lines nobody claimed are free); '
                    'for existing code use Class.method or a line range #L<a>-<b>' % (sym, path))
                return None
        n = len(regions.lines_of(text))
        if lines[0] > max(n, 1):
            out('%s has %d lines; %s starts after the end (code you add at the end needs no claim)' % (path, n, spec))
            return None
        res.append({'path': path, 'spec': spec.strip(), 'sym': sym, 'lines': [lines[0], min(lines[1], max(n, 1))]})
    return res


def resolve_pid(spec):
    """'self' -> enclosing agent pid; number -> that pid. Returns (pid, error)."""
    if spec == 'self':
        pid, _ = procs.agent_self()
        if not pid:
            return None, ('--pid self: no coding-agent process found above this shell; pass --pid PID '
                          'or set %s_AGENT_PID' % core.ENV)
        return pid, None
    try:
        pid = int(spec)
    except ValueError:
        return None, 'bad --pid: %s' % spec
    if not procs.pid_alive(pid):
        return None, 'no such process: %s' % spec
    return pid, None


def add(topic, by, desc='', ttl_min=120, pid=None, paths=(), share=False, renew=False, out=print):
    """Returns exit code: 0 claimed, 1 held/conflict, 2 usage error."""
    lease_pid = None
    if pid:
        lease_pid, err = resolve_pid(pid)
        if err:
            out(err)
            return 2
    with Store() as s:
        cur = s.claims.get(topic)
        if cur and cur['by'] != by:
            out('HELD by %s since %s: %s' % (cur['by'], core.hm(cur['since']), cur.get('desc', '')))
            s.events.append(('claim.conflict', dict(by=by, topic=topic, holder=cur['by'])))
            return 1
        if renew and not cur:
            out('not held by you')
            return 1
        specs = [p for p in paths if p.strip()]
        if specs:
            regs = make_regions([p for p in specs if regions.is_region(p)], out)
            if regs is None:
                return 2
            paths = [norm(p) for p in specs if not regions.is_region(p)]
        else:
            paths, regs = (cur or {}).get('paths', []), (cur or {}).get('regions', [])
        for f in {r['path'] for r in regs}:
            if regions.reanchor(s.claims, f):
                s.changed = True
        if (paths or regs) and not share:
            for k, c in s.claims.items():
                if k == topic or c.get('by') == by:
                    continue
                theirs = c.get('regions', [])
                clash = None
                for p in paths:
                    for q in c.get('paths', []):
                        if overlaps(p, q):
                            clash = clash or (q, q)
                    for r in theirs:
                        if overlaps(r['path'], p):
                            clash = clash or (regions.label(r), r['path'])
                for mine in regs:
                    for q in c.get('paths', []):
                        if overlaps(mine['path'], q):
                            clash = clash or (q, q)
                    for r in theirs:
                        if r['path'] == mine['path'] and regions.hits(tuple(mine['lines']), tuple(r['lines'])):
                            clash = clash or (regions.label(r), r['path'])
                if clash:
                    what, where = clash
                    out('PATH HELD by %s (%s, since %s): %s -- %s'
                        % (c['by'], k, core.hm(c['since']), what,
                           'claim other lines of the file (path#L<a>-<b> or path::symbol), or wait until it is '
                           'released (`%s events wait --kind claim.done`)' % core.NAME
                           if what != where or regs else 'use --share to work there anyway'))
                    s.events.append(('claim.conflict', dict(by=by, topic=topic, holder=c['by'],
                                                            holder_topic=k, path=where, region=what if what != where else None)))
                    return 1
        now = time.time()
        n = dict(cur or {})
        n.update(by=by, desc=desc or (cur or {}).get('desc', ''), since=(cur or {}).get('since', now),
                 until=now + ttl_min * 60)
        if paths:
            n['paths'] = paths
        elif specs:
            n.pop('paths', None)
        if regs:
            n['regions'] = regs
        elif specs:
            n.pop('regions', None)
        if lease_pid:
            n['pid'], n['pstart'] = lease_pid, procs.start_token(lease_pid)
        apid, kind = procs.agent_self()
        if apid:
            n['apid'], n['agent'] = apid, kind
        sid = core.env('SESSION')
        if sid:
            n['sid'] = sid
        s.claims[topic] = n
        s.changed = True
        for f in {r['path'] for r in regs}:      # the content these lines refer to: later changes are diffed against it
            text = regions.read(f)
            if text is not None and regions.snapshot_read(f) != text:
                regions.snapshot_write(f, text)
        s.events.append(('claim.renew' if cur else 'claim.add',
                         dict(by=by, topic=topic, msg=n['desc'][:120], ttl=ttl_min, pid=n.get('pid'),
                              paths=','.join(paths + [r['spec'] for r in regs]) or None)))
        out('claimed %s%s' % (topic, ''.join('\n  region %s' % regions.label(r) for r in regs)))
        _show_notes(paths + [r['path'] for r in regs], out)
        return 0


def release(topic, by=None, out=print, note=None):
    """Drop TOPIC (BY=None: whoever holds it). NOTE: a handoff note for the next agent on the claim's paths."""
    note = ' '.join(str(note).split()) if note else ''
    with Store() as s:
        c = s.claims.get(topic)
        if not (c and (not by or c['by'] == by)):
            if c:
                out('not held by you: %s is held by %s (a human can drop it with `%s release %s --force`)'
                    % (topic, c['by'], core.NAME, topic))
            else:
                out('not held: no live claim named %s (see `%s list`)' % (topic, core.NAME))
            return 1
        del s.claims[topic]
        s.changed = True
        s.events.append(('claim.done', dict(by=c['by'], topic=topic, held_s=int(time.time() - c['since']),
                                            note=note[:200] or None)))
    out('released %s' % topic)
    if note:
        from . import notes
        files = list(c.get('paths', [])) + [r['path'] for r in c.get('regions', [])]
        if files:
            notes.add(c['by'], topic, note, files, [regions.label(r) for r in c.get('regions', [])])
            out('  handoff note left on %s' % ', '.join(sorted(set(files))))
        else:
            out('  note kept in the event log only (the claim had no paths to attach it to)')
    return 0


def _show_notes(files, out):
    if not files:
        return
    from . import notes
    for n in notes.for_paths(files):
        out('  ' + notes.fmt(n))


def fmt(k, c):
    extra = ''
    if c.get('paths'):
        extra += ' [paths: %s]' % ', '.join(c['paths'])
    if c.get('regions'):
        extra += ' [regions: %s]' % ', '.join(regions.label(r) for r in c['regions'])
    if c.get('pid'):
        extra += ' [lease pid %s]' % c['pid']
    return '%s -- %s since %s, %s left: %s%s' % (k, c['by'], core.hm(c['since']), core.dur(c['until'] - time.time()),
                                                c.get('desc', ''), extra)


def cmd_list(as_json=False, out=print, claims=None):
    if claims is None:
        with Store() as s:
            d = dict(s.claims)
    else:
        d = dict(claims)
    if as_json:
        out(json.dumps(d, ensure_ascii=False, indent=1))
    elif not d:
        out('no active claims')
    else:
        for k, c in sorted(d.items(), key=lambda x: x[1]['since']):
            out(fmt(k, c))
    return 0


def cmd_check(topic, out=print):
    c = snapshot().get(topic)
    if c:
        out('HELD by %s: %s' % (c['by'], c.get('desc', '')))
        return 1
    out('free')
    return 0


def cmd_who(paths, out=print):
    d = snapshot()
    rc = 0
    me = procs.default_by()
    for p in paths:
        try:
            fp, sym, lines = regions.parse_spec(p)
        except regions.SpecError as e:
            out(str(e))
            return 2
        fp = norm(fp)
        if sym:
            lines = regions.find_symbol(fp, regions.read(fp) or '', sym)
            if not lines:
                out('no single definition named %s in %s' % (sym, fp))
                return 2
        hits = holders_of(fp, d)
        for k, c, q in hits:
            out('HELD by %s (%s, since %s): %s -- %s' % (c['by'], k, core.hm(c['since']), q, c.get('desc', '')))
            # someone looked and found it held: shows up in events/board/blame as "X waited for Y"
            core.emit('claim.wait', by=me, topic=k, holder=c['by'], path=q)
        rh = region_holders(fp, tuple(lines) if lines else None)
        for k, c, r in rh:
            out('HELD by %s (%s, since %s): %s -- %s' % (c['by'], k, core.hm(c['since']), regions.label(r),
                                                        c.get('desc', '')))
            core.emit('claim.wait', by=me, topic=k, holder=c['by'], path=fp, region=regions.label(r))
        if hits or rh:
            rc = 1
            if rh and not hits and not lines:
                out('  (region claims: other lines of %s are free; claim them with %s#L<a>-<b> or %s::NAME)'
                    % (fp, fp, fp))
        else:
            out('free: %s%s' % (fp, '' if not lines else ' lines %d-%d' % tuple(lines)))
        _show_notes([fp], out)
    return rc


def cmd_reap(out=print):
    with Store() as s:
        n = sum(1 for _, why in s.dropped.values() if why == 'reap')
        out('reaped %d dead lease(s), expired %d' % (n, len(s.dropped) - n))
    return 0
