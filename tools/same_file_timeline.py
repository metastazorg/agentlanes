#!/usr/bin/env python3
"""Turn a tools/same_file_demo.py recording into a readable timeline.

  python3 tools/same_file_timeline.py OUTDIR > OUTDIR/timeline.txt

One line per tool call and per answer that matters (agentlanes output, hook denials, edit errors), times in seconds
from the start of the first agent, plus the agentlanes events (claims, conflicts, blocks, edits with line numbers).
"""
import json
import os
import re
import sys


def short(s, n=150):
    s = re.sub(r'\s+', ' ', str(s)).strip()
    return s if len(s) <= n else s[:n - 3] + '...'


def main(d):
    rows = []
    work = json.load(open(os.path.join(d, 'summary.json'))).get('workdir', '')
    proj = os.path.join(work, 'proj') + '/' if work else None
    clean = (lambda s: s.replace(proj, '')) if proj else (lambda s: s)
    for f in sorted(os.listdir(d)):
        if not (f.startswith('agent-') and f.endswith('.jsonl')):
            continue
        name = f[:-6]
        pending = {}
        for l in open(os.path.join(d, f)):
            rec = json.loads(l)
            try:
                m = json.loads(rec['line'])
            except ValueError:
                continue
            t = rec['t']
            if m.get('type') == 'assistant':
                for c in m.get('message', {}).get('content', []):
                    if c.get('type') != 'tool_use':
                        continue
                    i = c.get('input', {})
                    if c['name'] == 'Bash':
                        what = '$ ' + short(clean(i.get('command', '')), 170)
                    elif c['name'] in ('Edit', 'MultiEdit'):
                        what = 'Edit %s: %s -> %s' % (clean(os.path.basename(i.get('file_path', ''))),
                                                      short(i.get('old_string', ''), 60), short(i.get('new_string', ''), 70))
                    elif c['name'] == 'Write':
                        what = 'Write %s (%d chars)' % (clean(i.get('file_path', '')), len(i.get('content', '')))
                    else:
                        what = '%s %s' % (c['name'], short(clean(json.dumps(i)), 90))
                    pending[c['id']] = c['name']
                    rows.append((t, name, what))
            elif m.get('type') == 'user':
                for c in m.get('message', {}).get('content', []) if isinstance(m.get('message', {}).get('content'), list) else []:
                    if c.get('type') != 'tool_result':
                        continue
                    tool = pending.get(c.get('tool_use_id'))
                    body = c.get('content')
                    if isinstance(body, list):
                        body = ' '.join(x.get('text', '') for x in body if isinstance(x, dict))
                    body = clean(str(body or ''))
                    if c.get('is_error'):
                        rows.append((t, name, '   ! ' + short(body, 260)))
                    elif tool == 'Bash' and body.strip():
                        rows.append((t, name, '   > ' + short(body, 200)))
            elif m.get('type') == 'result':
                rows.append((t, name, 'END (%s, %d turns, $%.4f): %s' % (m.get('subtype'), m.get('num_turns', 0),
                                                                      m.get('total_cost_usd') or 0,
                                                                      short(m.get('result', ''), 160))))
    ev = os.path.join(d, 'events.jsonl')
    if os.path.exists(ev):
        for l in open(ev):
            e = json.loads(l)
            if e['kind'] in ('claim.wait',):
                continue
            extra = ' '.join('%s=%s' % (k, short(v, 60)) for k, v in e.items()
                             if k not in ('t', 'kind', 'by', 'msg', 'pid', 'ttl'))
            rows.append((e['t'], '  events', '%-16s %-8s %s' % (e['kind'], e.get('by', ''), extra)))
    rows.sort(key=lambda r: r[0])
    for t, who, what in rows:
        print('%7.1f  %-8s %s' % (t, who, what))


if __name__ == '__main__':
    main(sys.argv[1])
