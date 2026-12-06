"""Editor-tool hooks for coding agents.

`agentlanes hook claude-code` is a Claude Code PreToolUse hook: it reads the hook JSON on stdin and denies an
Edit/Write/MultiEdit/NotebookEdit whose file is covered by a claim held by a *different* agent. Paths that nobody
claimed, and paths claimed by this same agent, pass through untouched (no output = normal permission flow).
A claim counts as "mine" when its agent pid is this session's agent process, or its `by` equals $AGENTLANES_AGENT.

Region claims (`a.py#L40-90`, `a.py::login`) let several agents share one file: an edit there is mapped to the lines
it changes and denied only if one of them lies in another agent's region. While the edit runs, the agent holds a short
write lease on the file (other agents' edits to it wait), so two tool calls never interleave their read-modify-write.
The same command handles PostToolUse: it drops the lease, re-anchors the regions and reports an edit that changed
another agent's region anyway (it cannot undo it; the event log names who did it).

`agentlanes hook codex` does the same for Codex PreToolUse on apply_patch (file paths are read from the patch).
`agentlanes hook cursor` does the same for Cursor preToolUse (experimental; Cursor expects an explicit answer).

Fail-open by default: if the hook itself cannot work (bad input, unreadable or corrupt state), the edit is allowed,
because a coordination tool must not stop all work when it breaks. With $AGENTLANES_STRICT=1 those cases deny the
edit with a message that says what is broken. Note that if the `agentlanes` command is missing from PATH, the hook
never runs at all and the agent's harness decides; `agentlanes init --claude-code --strict` writes a hook command
that denies in that case too.
"""
import json
import os
import re
import sys

from . import claims, core, procs, regions

STRICT_HINT = ('Coordination state is broken, so edits are blocked (strict mode, %s_STRICT=1). Run `%s doctor` '
               'to see why. A human can unset %s_STRICT to fall back to fail-open.')


def strict():
    return (core.env('STRICT') or '').strip().lower() not in ('', '0', 'false', 'no', 'off')


def _mine(c, my_pid, my_name):
    if my_pid and c.get('apid') == my_pid:
        return True
    if my_pid and c.get('pid') == my_pid:
        return True
    return bool(my_name) and c.get('by') == my_name


def _check_state():
    """Raise if the state directory or claims.json cannot be trusted (used in strict mode only)."""
    f = claims.claims_file()
    if os.path.exists(f):
        with open(f, encoding='utf-8') as fh:
            d = json.load(fh)          # ValueError on a corrupt file
        if not isinstance(d, dict):
            raise ValueError('%s is not a JSON object' % f)
    if not os.access(os.path.dirname(f), os.W_OK):
        raise OSError('state directory %s is not writable' % os.path.dirname(f))


def _me(my_pid, my_name, sid=None):
    """Who holds a write lease: the agent session if the harness tells us, else agent pid / name."""
    return 'sid:%s' % sid if sid else '%s/%s' % (my_pid or os.getppid(), my_name or '')


def _region_check(target, tool, ti, my_pid, my_name, me, snap):
    """Deny reason for an edit of TARGET against other agents' region claims, or None. May take the write lease."""
    p = os.path.realpath(target)
    if not regions.regions_on(snap, p):
        return None, None
    who = my_name or 'agent-%s' % (my_pid or '?')
    ok, holder = regions.write_lease(p, me, extra={'who': who, 'pid': my_pid})
    if not ok:
        return ('%s is being written by another agent right now (%s); nothing was changed. Retry this edit in a '
                'few seconds.' % (target, (holder or {}).get('who') or 'unknown')), None
    keep = False
    try:
        with claims.Store() as s:
            if regions.reanchor(s.claims, p):
                s.changed = True
            current = regions.read(p)
            ch, new = regions.edit_changes(tool, ti or {}, current)
            regs = regions.regions_on(s.claims, p)
            others = [(k, c, r) for k, c, r in regs if not _mine(c, my_pid, my_name)]
            mine = [(k, c, r) for k, c, r in regs if _mine(c, my_pid, my_name)]
            if ch is None and others:
                k, c, r = others[0]
                return ('%s is shared: other agents hold region claims in it (%s by %s, ...). This tool call cannot be '
                        'checked line by line; use the Edit tool for a change outside their lines.'
                        % (target, regions.label(r), c['by'])), None
            for a, b in ch or []:
                for k, c, r in others:
                    if regions.hits((a, b), tuple(r['lines'])):
                        what = 'line %d' % a if b <= a else 'lines %d-%d' % (a, b)
                        if b < a:
                            what = 'an insertion before line %d' % a
                        core.emit('claim.blocked', by=my_name or ('agent-%s' % my_pid if my_pid else None), topic=k,
                                  holder=c['by'], path=p, region=regions.label(r), tool=tool, lines=what)
                        return ('%s is held by %s (claim "%s": %s, since %s). Your edit changes %s there. Do not '
                                'edit those lines: change only lines outside other agents\' regions (the rest of the '
                                'file is free), or wait until %s releases it; `%s why %s` says until when.'
                                % (regions.label(r), c['by'], k, c.get('desc', ''), core.hm(c['since']), what,
                                   c['by'], core.NAME, target)), None
            extra = {'fp': {'%s|%d' % (k, i): regions.fingerprint(current, r['lines'])
                            for k, c, r in others for i, rr in enumerate(c.get('regions', [])) if rr is r}}
            if tool == 'Edit' and current is not None and ch:
                o = current.find(ti.get('old_string') or '\x00')
                span = (regions.line_at(current, o), regions.line_at(current, o + max(len(ti['old_string']) - 1, 0)))
                for k, c, r in mine:     # the holder rewrote lines of its own line region: what it writes joins it
                    if not r.get('sym') and regions.hits(span, tuple(r['lines'])):
                        extra['grow'] = [k, c['regions'].index(r), o]
                        break
            regions.write_lease(p, me, wait=0, extra=dict(extra, who=who, pid=my_pid))
            keep = True
            return None, ch
    finally:
        if not keep:
            regions.write_release(p, me)


def blocking_claim(targets, tool=None, ti=None, sid=None):
    """Return a deny reason if any of TARGETS is covered by another agent's claim, else None."""
    my_pid, _ = procs.agent_self()
    my_name = core.env('AGENT')
    snap = claims.snapshot()          # one locked read for the whole call (it used to be one or two per target)
    for target in targets:
        hits = [(k, c, q) for k, c, q in claims.holders_of(target, snap) if not _mine(c, my_pid, my_name)]
        if not hits:
            continue
        k, c, q = hits[0]
        core.emit('claim.blocked', by=my_name or ('agent-%s' % my_pid if my_pid else None), topic=k,
                  holder=c['by'], path=target, tool=tool)
        return ('%s is claimed by %s (claim "%s": %s, since %s). Do not edit it. Pick other work, or wait for the '
                'release (`%s events wait --kind claim.done --topic %s`); `%s why %s` says until when.'
                % (q, c['by'], k, c.get('desc', ''), core.hm(c['since']), core.NAME, k, core.NAME, target))
    me = _me(my_pid, my_name, sid)
    changed = {}
    for target in targets:
        reason, ch = _region_check(target, tool, ti, my_pid, my_name, me, snap)
        if reason:
            for t in targets:      # leases taken for earlier targets of this call
                regions.write_release(os.path.realpath(t), me)
            return reason
        if ch:
            changed[target] = ch
    for target in targets:   # allowed: record who is about to edit what (`agentlanes blame PATH`)
        try:
            lines = ','.join(('%d-%d' % (a, b) if b > a else ('%d' % a if b == a else 'ins@%d' % a))
                             for a, b in changed.get(target, [])[:20])
            core.emit('edit', by=my_name or ('agent-%s' % my_pid if my_pid else None), path=os.path.realpath(target),
                      tool=tool, lines=lines or None)
        except Exception:
            pass
    return None


def after_edit(targets, tool=None, ti=None, sid=None):
    """PostToolUse: release the write lease, re-anchor regions, grow the holder's own line region over what it just
    wrote, and report (not undo) a change to another agent's region. Returns a message for the agent or None."""
    my_pid, _ = procs.agent_self()
    my_name = core.env('AGENT')
    me = _me(my_pid, my_name, sid)
    msgs = []
    snap = None
    for target in targets:
        p = os.path.realpath(target)
        rec = regions.write_release(p, me)
        if snap is None:
            snap = claims.snapshot()
        if not regions.regions_on(snap, p):
            continue
        with claims.Store() as s:
            if regions.reanchor(s.claims, p):
                s.changed = True
            cur = regions.read(p)
            if not rec or cur is None:
                continue                      # lease expired meanwhile: others may have written, nothing to compare
            g = rec.get('grow')
            if g and g[0] in s.claims and g[1] < len(s.claims[g[0]].get('regions', [])) and ti:
                r = s.claims[g[0]]['regions'][g[1]]
                new = ti.get('new_string') or ''
                if g[2] >= 0 and cur[g[2]:g[2] + len(new)] == new and new:
                    a = regions.line_at(cur, g[2])
                    b = regions.line_at(cur, g[2] + len(new) - 1)
                    nl = [min(r['lines'][0], a), max(r['lines'][1], b)]
                    if nl != r['lines']:
                        r['lines'] = nl
                        s.changed = True
            for key, fp in (rec.get('fp') or {}).items():
                k, _, i = key.rpartition('|')
                c = s.claims.get(k)
                if not c or int(i) >= len(c.get('regions', [])):
                    continue
                r = c['regions'][int(i)]
                if regions.fingerprint(cur, r['lines']) != fp:
                    core.emit('region.clobbered', by=my_name or ('agent-%s' % my_pid if my_pid else None), topic=k,
                              holder=c['by'], path=p, region=regions.label(r), tool=tool)
                    msgs.append('This edit changed %s, which %s holds (claim "%s"). Undo that part of your change; '
                                'only edit lines outside other agents\' regions.' % (regions.label(r), c['by'], k))
    return ' '.join(msgs) or None


def _abs(p, cwd):
    p = os.path.expanduser(p.strip())
    return p if os.path.isabs(p) else os.path.join(cwd or os.getcwd(), p)


PATCH_FILE_RE = re.compile(r'^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$', re.M)


def patch_paths(patch):
    """File paths named in a Codex apply_patch body (`*** Update File: x`, `*** Move to: y`, ...)."""
    return [a or b for a, b in PATCH_FILE_RE.findall(patch or '')]


def targets_of(data):
    ti = data.get('tool_input') or {}
    if not isinstance(ti, dict):
        return []
    cwd = data.get('cwd')
    out = []
    for key in ('file_path', 'notebook_path', 'path', 'target_file', 'filePath'):
        v = ti.get(key)
        if isinstance(v, str) and v.strip():
            out.append(_abs(v, cwd))
    if data.get('tool_name') in ('apply_patch', 'Edit', 'Write') or '*** Begin Patch' in str(ti.get('command', '')):
        out += [_abs(p, cwd) for p in patch_paths(str(ti.get('command') or ti.get('input') or ''))]
    return list(dict.fromkeys(out))


def decide(stdin):
    """(reason_or_None, tool, event). Raises only in strict mode."""
    try:
        data = json.load(stdin)
        if not isinstance(data, dict):
            raise ValueError('hook input is not a JSON object')
    except ValueError:
        if strict():
            raise
        return None, None, None   # never break the agent on malformed input
    targets = targets_of(data)
    tool, event = data.get('tool_name'), data.get('hook_event_name')
    if not targets:
        return None, tool, event
    ti = data.get('tool_input') if isinstance(data.get('tool_input'), dict) else {}
    if event in ('PostToolUse', 'PostToolUseFailure'):
        try:
            return after_edit(targets, tool, ti, data.get('session_id')), tool, event
        except Exception:
            return None, tool, event    # after the fact: never fail the agent's turn
    if strict():
        _check_state()
    try:
        return blocking_claim(targets, tool, ti, data.get('session_id')), tool, event
    except Exception:
        if strict():
            raise
        return None, tool, event


def _run(stdin, emit_deny, emit_allow=None, emit_error=None, emit_post=None):
    try:
        reason, _, event = decide(stdin)
    except Exception as e:
        msg = STRICT_HINT % (core.ENV, core.NAME, core.ENV) + ' Error: %s: %s' % (type(e).__name__, e)
        (emit_error or emit_deny)(msg)
        return 0
    if event in ('PostToolUse', 'PostToolUseFailure'):
        if reason and emit_post:
            emit_post(reason)
        return 0
    if reason:
        emit_deny(reason)
    elif emit_allow:
        emit_allow()
    return 0


def _pretool_deny(out):
    def f(reason):
        json.dump({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                          'permissionDecisionReason': reason}}, out)
        out.write('\n')
    return f


def _posttool_report(out):
    def f(reason):   # PostToolUse: the edit already happened; "block" hands the reason to the model as feedback
        json.dump({'decision': 'block', 'reason': reason,
                   'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': reason}}, out)
        out.write('\n')
    return f


def claude_code(stdin=None, out=None):
    """Claude Code PreToolUse and PostToolUse. No output = no opinion (normal permission flow)."""
    out = out or sys.stdout
    return _run(stdin or sys.stdin, _pretool_deny(out), emit_post=_posttool_report(out))


def codex(stdin=None, out=None):
    """Codex PreToolUse (apply_patch / Edit / Write matchers). Same JSON answer as Claude Code."""
    out = out or sys.stdout
    return _run(stdin or sys.stdin, _pretool_deny(out))


def cursor(stdin=None, out=None):
    """Cursor preToolUse (matcher Write). Cursor treats empty output as invalid, so always answer."""
    out = out or sys.stdout

    def answer(obj):
        json.dump(obj, out)
        out.write('\n')
    return _run(stdin or sys.stdin,
                lambda reason: answer({'permission': 'deny', 'agent_message': reason, 'user_message': reason}),
                lambda: answer({'permission': 'allow'}))


ADAPTERS = {'claude-code': claude_code, 'codex': codex, 'cursor': cursor}
