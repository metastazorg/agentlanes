"""Handoff notes: what an agent leaves behind for the next agent that works on the same paths.

    agentlanes release TOPIC --note "tests in test_auth.py still fail on the token refresh; do not touch login()"

The note is stored with the paths (and regions) the released claim covered. The next agent that claims, asks `who`
or `why` about an overlapping path sees it, with who left it and when. Notes are not messages to one agent: they
stay attached to the paths until a newer note on the same paths replaces them or they get old
($AGENTLANES_NOTE_DAYS, default 7). State: <state>/notes.json under flock; the note is also in the claim.done event.
"""
import os
import time

from . import core

MAX_NOTES = 200
MAX_LEN = 2000


def notes_file():
    return core.path('notes.json')


def _days():
    try:
        return float(core.env('NOTE_DAYS', 7))
    except ValueError:
        return 7.0


def _overlaps(a, b):
    return a == b or a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')


def _live(d, now):
    keep = now - _days() * 86400
    return [n for n in (d if isinstance(d, list) else [])
            if isinstance(n, dict) and isinstance(n.get('files'), list) and n.get('t', 0) >= keep]


def add(by, topic, text, files, where=(), now=None):
    """Store a note on FILES (normalised paths). WHERE: human labels of the regions it covered. Returns the note."""
    now = now or time.time()
    text = ' '.join(str(text).split())[:MAX_LEN]
    files = sorted(set(files))
    note = {'t': round(now, 3), 'by': by, 'topic': topic, 'note': text, 'files': files, 'where': list(where)}
    f = notes_file()
    with core.locked(f):
        d = _live(core.load_json(f, []), now)
        d = [n for n in d if sorted(n['files']) != files]      # a newer note on the same paths replaces the old one
        d.append(note)
        core.save_json(f, d[-MAX_NOTES:])
    return note


def for_paths(paths, now=None, limit=3):
    """Notes on any of PATHS (files or dirs, normalised), newest first."""
    now = now or time.time()
    d = _live(core.load_json(notes_file(), []), now)
    hits = [n for n in d if any(_overlaps(p, q) for p in paths for q in n['files'])]
    return sorted(hits, key=lambda n: -n.get('t', 0))[:limit]


def fmt(n, now=None):
    now = now or time.time()
    where = ' on %s' % ', '.join(n['where']) if n.get('where') else ''
    return 'handoff note from %s (claim "%s"%s, %s ago): %s' % (n.get('by', '?'), n.get('topic', '?'), where,
                                                                core.dur(now - n.get('t', now)), n.get('note', ''))


def cmd_list(path=None, as_json=False, out=print):
    import json
    from .claims import norm
    now = time.time()
    if path:
        rows = for_paths([norm(path)], now, limit=MAX_NOTES)
    else:
        rows = sorted(_live(core.load_json(notes_file(), []), now), key=lambda n: -n.get('t', 0))
    if as_json:
        out(json.dumps(rows, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        out('no handoff notes%s (leave one with `%s release TOPIC --note TEXT`)'
            % (' on %s' % norm(path) if path else '', core.NAME))
        return 0
    for n in rows:
        out(fmt(n, now))
        out('    files: %s' % ', '.join(os.path.relpath(f) if f.startswith(os.getcwd() + os.sep) else f
                                       for f in n['files']))
    return 0
