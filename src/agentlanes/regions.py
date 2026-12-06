"""Region claims: several agents on the SAME file, each owning a part of it.

A path spec may name a part of a file instead of the whole file:

  src/a.py#L40-90     lines 40..90 (1-based, inclusive); `#L40` is one line
  src/a.py::login     a symbol: function/class/method (`Auth.login`, or just `login` when that name is unique)

Regions are re-anchored whenever the file changes, never trusted as raw line numbers:
  * symbol regions are looked up again in the current content (Python: `ast`; other languages: a definition-line
    regex plus brace or indentation matching);
  * line regions (and symbols that cannot be found, e.g. while the file does not parse) are carried through a line
    diff between the last content agentlanes saw (a snapshot in the state dir) and the current content, so lines
    inserted above a region move it down, lines inserted inside it grow it.

An edit is mapped to the lines it really changes (a line diff of the old and new text, restricted to the edited
span for Edit), and it is refused when a changed line lies inside a region another agent holds. Lines nobody claimed
stay free, like files nobody claimed.

A short per-file write lease (taken by the PreToolUse hook, released by PostToolUse, or after a few seconds) makes
each tool call's read-modify-write of a shared file atomic with respect to the other agents' tool calls.
"""
import os
import re
import time

from . import core

# ast, difflib and hashlib are imported inside the functions that need them: most hook calls touch files without
# region claims and never get that far.

SPEC_RE = re.compile(r'^(?P<path>.+?)(?:#L(?P<a>\d+)(?:-L?(?P<b>\d+))?|::(?P<sym>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*))$')


class SpecError(ValueError):
    pass


# ------------------------------------------------------------------ specs

def parse_spec(spec):
    """'a.py#L3-9' -> ('a.py', None, (3, 9)); 'a.py::f' -> ('a.py', 'f', None); 'a.py' -> ('a.py', None, None)."""
    m = SPEC_RE.match(spec.strip())
    if not m:
        return spec.strip(), None, None
    if m.group('sym'):
        return m.group('path'), m.group('sym'), None
    a = int(m.group('a'))
    b = int(m.group('b') or a)
    if a < 1 or b < a:
        raise SpecError('bad line range in %s (need #L<first>-<last>, first >= 1, last >= first)' % spec)
    return m.group('path'), None, (a, b)


def is_region(spec):
    try:
        _, sym, lines = parse_spec(spec)
    except SpecError:
        return True
    return bool(sym or lines)


def label(r):
    """Human form of a stored region: 'src/a.py::login (L40-61)'."""
    s, e = r['lines']
    where = 'L%d-%d' % (s, e) if e >= s else 'empty'
    return '%s%s (%s)' % (r['path'], '::' + r['sym'] if r.get('sym') else '', where) if r.get('sym') else \
        '%s#%s' % (r['path'], where)


# ------------------------------------------------------------------ reading files

def read(path):
    """File content as text, or None if it does not exist / is not readable text."""
    try:
        with open(path, 'rb') as fh:
            data = fh.read()
    except OSError:
        return None
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return data.decode('latin-1')


def lines_of(text):
    return (text or '').splitlines(keepends=True)


def line_at(text, offset):
    """1-based line number of character OFFSET."""
    return text.count('\n', 0, offset) + 1


# ------------------------------------------------------------------ symbols

DEF_RE = r'^(?P<ind>[ \t]*)(?:(?:export|default|public|private|protected|static|async|pub|override|final|abstract)\s+)*' \
         r'(?:def|class|function\*?|func|fn|sub|interface|struct|enum|trait|impl|module|type|const|let|var)\s+' \
         r'(?:\([^)]*\)\s*)?%s\b'
METHOD_RE = r'^(?P<ind>[ \t]*)(?:(?:public|private|protected|static|async|get|set|override)\s+)*%s\s*\([^;]*$'


def py_symbols(text):
    """{qualified name: (first line, last line)} for Python functions/classes; None if the text does not parse."""
    import ast
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    out = {}

    def walk(body, prefix):
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = prefix + n.name
                first = min([d.lineno for d in n.decorator_list] + [n.lineno])
                out.setdefault(q, (first, n.end_lineno))
                walk(n.body, q + '.')
            elif isinstance(n, (ast.If, ast.Try, ast.With, ast.AsyncWith)):   # defs under `if TYPE_CHECKING:` etc.
                for part in ('body', 'orelse', 'finalbody'):
                    walk(getattr(n, part, []) or [], prefix)
                for h in getattr(n, 'handlers', []) or []:
                    walk(h.body, prefix)
    walk(tree.body, '')
    return out


def _code(line):
    """Crude: drop string literals and // comments so their braces do not count."""
    return re.sub(r'(["\'`])(?:\\.|(?!\1).)*\1', '""', line.split('//')[0])


def _block_end(ls, i):
    """Last line index of the definition starting at line index I: brace matching when a brace opens within its
    first three lines, else indentation (Python-like, YAML-like)."""
    if '{' in ''.join(_code(l) for l in ls[i:i + 3]):
        depth, opened = 0, False
        for j in range(i, len(ls)):
            for ch in _code(ls[j]):
                if ch == '{':
                    depth, opened = depth + 1, True
                elif ch == '}':
                    depth -= 1
            if opened and depth <= 0:
                return j
        return len(ls) - 1
    ind = len(ls[i]) - len(ls[i].lstrip())
    last = i
    for j in range(i + 1, len(ls)):
        st = ls[j].strip()
        if not st:
            continue
        if len(ls[j]) - len(ls[j].lstrip()) <= ind and not st.startswith((')', ']', '}')):
            break
        last = j
    return last


def generic_symbols(text, name):
    """[(first, last)] candidates for NAME in a non-Python file (last part of a dotted name is used)."""
    leaf = re.escape(name.split('.')[-1])
    ls = text.splitlines()
    hits = []
    for pat in (DEF_RE % leaf, METHOD_RE % leaf):
        rx = re.compile(pat)
        for i, l in enumerate(ls):
            if rx.match(l) and not l.lstrip().startswith(('//', '#', '*')):
                hits.append((i + 1, _block_end(ls, i) + 1))
        if hits:
            break
    return hits


def find_symbol(path, text, sym):
    """(first, last) of SYM in TEXT, or None when it is not there (or not uniquely there)."""
    first_line = (text or '').split('\n', 1)[0]
    if path.endswith(('.py', '.pyi')) or (first_line.startswith('#!') and 'python' in first_line):
        syms = py_symbols(text)
        if syms is not None:
            if sym in syms:
                return syms[sym]
            cand = [v for k, v in syms.items() if k.endswith('.' + sym)]
            return cand[0] if len(cand) == 1 else None
        return None
    hits = generic_symbols(text, sym)
    return hits[0] if len(hits) == 1 else None


# ------------------------------------------------------------------ diff mapping

def opcodes(old_lines, new_lines):
    import difflib
    return difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()


def map_range(ops, s, e):
    """Carry 1-based inclusive [S, E] through diff OPS. Inserts inside the range grow it; replaced boundary lines
    map to the edges of their replacement; a range deleted entirely becomes empty (e < s) at its new position."""
    if e < s:   # empty region: keep it as a position
        pos = _map_pos(ops, s - 1)
        return pos + 1, pos
    s0, e0 = s - 1, e - 1
    ns = ne = None
    for tag, i1, i2, j1, j2 in ops:
        if ns is None and i1 <= s0 < i2:
            ns = j1 + (s0 - i1) if tag == 'equal' else j1
        if ne is None and i1 <= e0 < i2:
            ne = j1 + (e0 - i1) if tag == 'equal' else j2 - 1
    if ns is None:
        ns = _map_pos(ops, s0)
    if ne is None:
        ne = _map_pos(ops, e0 + 1) - 1
    return ns + 1, ne + 1


def _map_pos(ops, i):
    """New index of the gap before old line index I."""
    for tag, i1, i2, j1, j2 in ops:
        if i1 <= i < i2:
            return j1 + (i - i1) if tag == 'equal' else j1
    return ops[-1][4] if ops else i


def changes(old_text, new_text, offset=0):
    """Changed old-line spans of OLD -> NEW as [(first, last)] 1-based; a pure insertion before old line k is
    (k, k-1). OFFSET is added to every line (for diffs of a slice)."""
    out = []
    for tag, i1, i2, j1, j2 in opcodes(lines_of(old_text), lines_of(new_text)):
        if tag != 'equal':
            out.append((i1 + 1 + offset, i2 + offset))
    return out


def hits(change, region_lines):
    """Does a change (first, last) touch region lines (s, e)? Insertions touch only when strictly inside."""
    a, b = change
    s, e = region_lines
    if e < s:
        return False
    if b < a:   # insertion before line a: inside when s < a <= e
        return s < a <= e
    return a <= e and s <= b


# ------------------------------------------------------------------ what an edit changes

def _full_lines(text, start, end):
    """Expand char span [start, end) to whole lines: (line_first, char_start, char_end)."""
    ls = text.rfind('\n', 0, start) + 1
    le = text.find('\n', end)
    le = len(text) if le < 0 else le + 1
    return line_at(text, ls), ls, le


def edit_changes(tool, ti, current):
    """Changed line spans (in CURRENT's numbering) of a Claude Code edit tool call, and the new content.
    Returns (changes, new_text). (None, None) = cannot tell (unknown tool/shape): treat as whole-file.
    ([], None) = the edit will not apply (old_string missing): nothing to protect."""
    if current is None:
        return [], None
    if tool == 'Write':
        new = ti.get('content')
        if not isinstance(new, str):
            return None, None
        return changes(current, new), new
    if tool == 'Edit':
        edits = [ti]
    elif tool == 'MultiEdit':
        edits = ti.get('edits')
        if not isinstance(edits, list):
            return None, None
    else:
        return None, None
    text = current
    for ed in edits:
        old, new, every = ed.get('old_string'), ed.get('new_string'), bool(ed.get('replace_all'))
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            return None, None
        if old not in text:
            return ([], None) if tool == 'Edit' else (None, None)
        text = text.replace(old, new) if every else text.replace(old, new, 1)
    if tool == 'Edit':
        # diff only the edited span(s): an unrelated identical line elsewhere cannot be blamed for the change
        out, pos, delta = [], 0, 0
        old, new = ti['old_string'], ti['new_string']
        while True:
            o = current.find(old, pos)
            if o < 0:
                break
            first, cs, ce = _full_lines(current, o, o + len(old))
            before, after = current[cs:o], current[o + len(old):ce]
            out += changes(before + old + after, before + new + after, offset=first - 1)
            pos = o + len(old)
            if not ti.get('replace_all'):
                break
        return out, text
    return changes(current, text), text


# ------------------------------------------------------------------ snapshots + re-anchoring (call under the claims lock)

def _snap_file(path):
    import hashlib
    return core.path('regions', hashlib.sha1(path.encode('utf-8', 'surrogateescape')).hexdigest()[:20] + '.snap')


def snapshot_read(path):
    return read(_snap_file(path))


def snapshot_write(path, text):
    f = _snap_file(path)
    if text is None:
        try:
            os.unlink(f)
        except OSError:
            pass
        return
    tmp = '%s.%d.tmp' % (f, os.getpid())
    with open(tmp, 'w', encoding='utf-8', errors='surrogateescape', newline='') as fh:
        fh.write(text)
    os.replace(tmp, f)


def regions_on(claims, path):
    """[(topic, claim, region)] for every region claimed on PATH."""
    return [(k, c, r) for k, c in claims.items() for r in c.get('regions', []) if r.get('path') == path]


def reanchor(claims, path, current=None):
    """Bring every region on PATH up to date with the file's current content. Returns True if claims changed."""
    regs = regions_on(claims, path)
    if not regs:
        return False
    current = read(path) if current is None else current
    if current is None:
        return False
    snap = snapshot_read(path)
    changed = False
    ops = None
    if snap is not None and snap != current:
        ops = opcodes(lines_of(snap), lines_of(current))
    for _, _, r in regs:
        old = tuple(r['lines'])
        nl = None
        if r.get('sym'):
            nl = find_symbol(path, current, r['sym'])
        if nl is None and ops is not None:
            nl = map_range(ops, *old)
        if nl is not None and tuple(nl) != old:
            r['lines'] = list(nl)
            changed = True
    if snap != current:
        snapshot_write(path, current)
    return changed


def fingerprint(text, lines):
    import hashlib
    s, e = lines
    return hashlib.sha1(''.join(lines_of(text)[max(s - 1, 0):max(e, 0)]).encode('utf-8', 'surrogateescape')).hexdigest()[:16]


# ------------------------------------------------------------------ per-file write lease

def _locks_file():
    return core.path('filelocks.json')


WRITE_TTL = 5.0     # seconds a write lease lives without PostToolUse (Claude Code writes within ms of the hook)


def _lease_free(cur, me, now):
    """A lease is free when it is missing, expired, ours, or its holder's agent process is gone (a crash between
    PreToolUse and PostToolUse must not make the other agents wait out WRITE_TTL)."""
    if not cur or cur.get('until', 0) <= now or cur.get('me') == me:
        return True
    pid = cur.get('pid')
    if pid:
        from . import procs
        return not procs.pid_alive(pid)
    return False


def write_lease(path, me, wait=None, extra=None):
    """Take the short write lease on PATH for ME (a string). Waits up to WAIT seconds. Returns (ok, holder)."""
    wait = float(core.env('EDIT_WAIT', 8) if wait is None else wait)
    deadline = time.time() + wait
    f = _locks_file()
    while True:
        with core.locked(f):
            d = core.load_json(f, {})
            d = d if isinstance(d, dict) else {}
            now = time.time()
            cur = d.get(path)
            if _lease_free(cur, me, now):
                d = {k: v for k, v in d.items() if isinstance(v, dict) and v.get('until', 0) > now}
                d[path] = dict(me=me, until=now + WRITE_TTL, since=now, **(extra or {}))
                core.save_json(f, d, durable=False)     # lives for seconds: no fsync on every edit
                return True, None
        if time.time() >= deadline:
            return False, cur
        time.sleep(0.03)


def write_release(path, me):
    """Drop ME's write lease on PATH; returns the lease record (with what PreToolUse stored) or None."""
    f = _locks_file()
    with core.locked(f):
        d = core.load_json(f, {})
        d = d if isinstance(d, dict) else {}
        cur = d.get(path)
        if not cur or cur.get('me') != me:
            return None
        del d[path]
        core.save_json(f, d, durable=False)
        return cur

