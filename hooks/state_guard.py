"""agent-state guard: a Claude Code PreToolUse hook for STATE.md and HISTORY.md.

Denies:
  - Write over an existing STATE.md or HISTORY.md of a project: a whole-file rewrite loses the lines that parallel
    chats added a minute ago. STATE.md is changed by small Edits, the journal by `state.py add`.
  - an Edit/MultiEdit/Write that grows STATE.md over the cap (40 lines, 4000 chars): the next chat would not see the
    tail. An edit that shortens the file always passes.
Everything else passes silently. Pure standard library.
"""
import json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import state  # noqa: E402

OVERWRITE = ('agent-state: a Write would replace the whole {name}, and lines added by parallel chats would be lost. '
             'Change STATE.md with small Edits; add journal lines with {add}.')
OVERFLOW = ('agent-state: after this edit STATE.md would be {lines} lines and {chars} chars, over the cap ({cap_lines} '
            'lines, {cap_chars} chars), and the next chat would not see its tail. First shorten it with small Edits: '
            'done work as a journal line ({add}), stale items removed; keep only "now", the next step and the main '
            'open problems. Then repeat this edit.')


def project_file(path):
    """The file sits at the root of a project (next to its STATE.md)."""
    p = os.path.abspath(path)
    d = state.folder(os.path.dirname(p))
    return bool(d) and state.same(d, os.path.dirname(p))


def check(tool, ti):
    path = str(ti.get('file_path') or '')
    name = os.path.basename(path)
    if not path or name not in state.JOURNAL or tool not in ('Write', 'Edit', 'MultiEdit'):
        return None
    if tool == 'Write' and os.path.isfile(path) and project_file(path):
        return OVERWRITE.format(name=name, add=state.ADD)
    if name != 'STATE.md':
        return None
    p = os.path.abspath(path)
    exists = os.path.isfile(p)
    if exists and not project_file(p):
        return None  # a STATE.md deeper inside a project is just a file
    old = state.read(p) or ''
    if tool == 'Write':
        new = str(ti.get('content') or '')
    else:
        new = old
        for e in (ti.get('edits') if tool == 'MultiEdit' else [ti]) or []:
            o, n = str(e.get('old_string') or ''), str(e.get('new_string') or '')
            if not o or o not in new:
                return None  # the edit will not apply anyway; let the tool say so
            new = new.replace(o, n) if e.get('replace_all') else new.replace(o, n, 1)
    size = state.over(new)
    if not size or (len(new) <= len(old) and new.count('\n') <= old.count('\n')):
        return None
    return OVERFLOW.format(lines=size[0], chars=size[1], cap_lines=state.CAP_LINES, cap_chars=state.CAP_CHARS,
                           add=state.ADD)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    reason = check(data.get('tool_name') or '', data.get('tool_input') or {})
    if reason:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                                 'permissionDecisionReason': reason}}))


if __name__ == '__main__':
    main()
