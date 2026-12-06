"""`agentlanes why PATH`: why is (or would be) an edit of PATH refused, by whom, until when, and what to do now.

It puts together what is otherwise spread over `who`, `list`, `events` and `blame`:
  * every claim that covers PATH (a whole-path or directory claim, or a region of the file), with the holder, the
    claim's description, how long it has been held and how it ends (when the lease process exits / at the TTL);
  * how long that holder usually keeps a claim (median of its recent releases) and so roughly when PATH should be free;
  * the latest refusals and conflicts on PATH (who was turned away, with which tool, on which lines);
  * the handoff notes left on PATH;
  * the exact next command: wait for that claim's release, claim other lines, or (humans) force it.
Exit code: 1 if another agent holds PATH (or part of it), else 0. Also the MCP tool `why`.
"""
import json
import statistics
import time

from . import claims, core, notes, procs, regions

HISTORY_DAYS = 7
REFUSALS = ('claim.blocked', 'claim.conflict', 'region.clobbered')


def _is_mine(c, me, my_pid):
    """The editor hook's own test (so `why` and the hook never disagree), plus the default `--by` name."""
    from .hook import _mine
    return _mine(c, my_pid, core.env('AGENT')) or c.get('by') == me


def typical_hold(by, now=None):
    """(median seconds, n) of BY's claim releases in the last HISTORY_DAYS days, or (None, 0)."""
    now = now or time.time()
    held = [e['held_s'] for e in core.recent_events(
        200, since=now - HISTORY_DAYS * 86400,
        match=lambda e: e.get('kind') == 'claim.done' and e.get('by') == by and isinstance(e.get('held_s'), (int, float)))]
    return (statistics.median(held), len(held)) if held else (None, 0)


def _touches(e, fp):
    p = e.get('path')
    return isinstance(p, str) and claims.overlaps(claims.norm(p), fp)


def collect(spec, now=None):
    """Everything `why` knows about SPEC, as a dict (the --json output)."""
    now = now or time.time()
    path, sym, lines = regions.parse_spec(spec)
    fp = claims.norm(path)
    if sym:
        lines = regions.find_symbol(fp, regions.read(fp) or '', sym)
        if not lines:
            raise regions.SpecError('no single definition named %s in %s' % (sym, fp))
    me = procs.default_by()
    my_pid, _ = procs.agent_self()
    holders = []
    snap = claims.snapshot()
    rows = [(k, c, q, None) for k, c, q in claims.holders_of(fp, snap)]
    rows += [(k, c, r['path'], r) for k, c, r in claims.region_holders(fp, tuple(lines) if lines else None)]
    for k, c, q, r in rows:
        pid = c.get('pid')
        med, n = typical_hold(c['by'], now)
        h = {'topic': k, 'by': c['by'], 'desc': c.get('desc', ''), 'held': q if r is None else regions.label(r),
             'kind': 'region' if r else ('directory' if q != fp else 'file'), 'since': c.get('since'),
             'until': c.get('until'), 'lease_pid': pid, 'mine': bool(_is_mine(c, me, my_pid)),
             'typical_hold_s': med, 'history_n': n}
        if med is not None and c.get('since'):
            h['expected_free'] = c['since'] + med
        holders.append(h)
    refusals = core.recent_events(5, since=now - 86400, match=lambda e: e.get('kind') in REFUSALS and _touches(e, fp))
    return {'path': fp, 'lines': list(lines) if lines else None, 'me': me, 'holders': holders,
            'refusals': refusals, 'notes': notes.for_paths([fp], now), 'now': now}


def render(d, out=print):
    now = d['now']
    fp = d['path']
    what = fp + (' lines %d-%d' % tuple(d['lines']) if d['lines'] else '')
    others = [h for h in d['holders'] if not h['mine']]
    mine = [h for h in d['holders'] if h['mine']]
    if others:
        out('BLOCKED: %s is held by %s' % (what, ', '.join(sorted({h['by'] for h in others}))))
    elif mine:
        out('YOURS: %s is held by you (%s); your edits pass, other agents are refused' % (what, d['me']))
    else:
        out('FREE: nobody holds %s; an edit would pass' % what)
    for h in others + mine:
        kind = {'directory': 'directory claim on %s' % h['held'], 'region': 'region %s' % h['held'],
                'file': 'file claim'}[h['kind']]
        out('')
        out('  claim "%s" by %s%s: %s' % (h['topic'], h['by'], ' (you)' if h['mine'] else '', h['desc'] or '(no description)'))
        out('    covers:  %s' % kind)
        out('    held:    since %s (%s)' % (core.hm(h['since']), core.dur(now - h['since'])))
        ends = 'at %s at the latest (TTL, %s left)' % (core.hm(h['until']), core.dur(h['until'] - now))
        if h['lease_pid']:
            ends = 'when process %s exits (it is running), or %s' % (h['lease_pid'], ends)
        out('    ends:    ' + ends)
        if h['typical_hold_s'] is not None:
            exp = h['expected_free']
            when = ('around %s' % core.hm(exp)) if exp > now else 'already overdue (held longer than usual)'
            out('    usually: %s keeps a claim %s (median of %d release%s in %d days); expected free %s'
                % (h['by'], core.dur(h['typical_hold_s']), h['history_n'], '' if h['history_n'] == 1 else 's',
                   HISTORY_DAYS, when))
    for e in d['refusals'][::-1]:
        if e['kind'] == 'claim.conflict':
            s = '%s could not claim it (held by %s, claim "%s")' % (e.get('by', '?'), e.get('holder', '?'),
                                                                   e.get('holder_topic', e.get('topic', '?')))
        elif e['kind'] == 'region.clobbered':
            s = '%s changed %s held by %s anyway' % (e.get('by', '?'), e.get('region', 'a region'), e.get('holder', '?'))
        else:
            s = '%s was refused: %s%s (held by %s, claim "%s")' % (
                e.get('by', '?'), e.get('tool') or 'edit', ' of %s' % e['lines'] if e.get('lines') else '',
                e.get('holder', '?'), e.get('topic', '?'))
        out('  %s  %s' % (time.strftime('%H:%M:%S', time.localtime(e.get('t', 0))), s))
    for n in d['notes']:
        out('  ' + notes.fmt(n, now))
    if others:
        h = others[0]
        out('')
        out('next:')
        out('  wait for it:     %s events wait --kind claim.done --topic %s --timeout 900' % (core.NAME, json.dumps(h['topic'])
                                                                                          if ' ' in h['topic'] else h['topic']))
        if h['kind'] == 'region' or any(o['kind'] == 'region' for o in others):
            out('  or work beside:  lines outside the held regions are free; claim yours with %s#L<a>-<b> or %s::NAME'
                % (fp, fp))
        else:
            out('  or pick other work; `%s list` shows what is free' % core.NAME)
        out('  humans only:     %s release %s --force' % (core.NAME, h['topic']))


def cmd_why(specs, as_json=False, out=print):
    rc = 0
    res = []
    for i, spec in enumerate(specs):
        try:
            d = collect(spec)
        except regions.SpecError as e:
            out(str(e))
            return 2
        res.append(d)
        if any(not h['mine'] for h in d['holders']):
            rc = 1
        if not as_json:
            if i:
                out('')
            render(d, out)
    if as_json:
        out(json.dumps(res if len(res) > 1 else res[0], ensure_ascii=False, indent=1, default=str))
    return rc
