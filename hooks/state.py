"""agent-state: shared "what's happening now" for many AI coding agents working on one project.

Three things per project:
  STATE.md    - what is true now (current work, next step, open problems). Capped: 40 lines, 4000 chars.
  HISTORY.md  - append-only journal, one line per event, written by `state.py add`.
  beacons     - ~/.agent-state/live/<agent>-<session>.json: who is working here right now.

Claude Code hooks (stdin JSON):
  SessionStart - injects STATE.md (capped), the last journal lines and the live neighbours of this project;
                 a neighbour in the same checkout -> asks the new chat to move into its own git worktree.
  Stop         - updates the chat's beacon; sends the chat back once if it edited project files and wrote no
                 journal line (at most once an hour), or if it pushed STATE.md over the cap this turn.

Any agent (Codex, OpenCode, Gemini, ...) from the shell:
  python state.py init                         create STATE.md and HISTORY.md in the current repo
  python state.py add "done: ..." [--agent codex] [--folder <project>]
  python state.py beacon --agent <name> --session <id> --cwd <dir> [--prompt ...] [--edits a,b]

A project is the nearest folder above cwd that has a STATE.md. A git worktree that lives elsewhere finds its
project through the shared .git folder. No git processes are started: everything is read from .git files.
Pure standard library, Python 3.8+.
"""
import datetime as dt, hashlib, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ADD = f'python {HERE.replace(os.sep, "/")}/state.py add "done: ..."'
CAP_LINES, CAP_CHARS, HISTORY_TAIL = 40, 4000, 5
QUIET = dt.timedelta(minutes=60)    # after a journal line or a reminder the chat is left alone for an hour
TAIL_BYTES = 8_000_000              # how much of the transcript to read from the end
MARK = 'wrote no journal line'      # marks our own reminder in the transcript
EDIT_TOOLS = {'Edit', 'Write', 'MultiEdit', 'NotebookEdit'}
SHELL_TOOLS = {'Bash', 'PowerShell'}
# a shell command that writes files: redirect to a path, in-place edit, commit, copy/move/remove
SHELL_WRITE = re.compile(r'(?<![<>=!\-\d])>{1,2}\s*["\']?(?!/dev/null|\$null|nul\b)[^\s"\'|&;<>()]*[./\\][^\s"\'|&;<>()]*'
                         r'|\bsed\s+-i|\bgit\s+(?:-C\s+\S+\s+)?commit\b|\b(?:Set|Add|Out)-(?:Content|File)\b'
                         r'|\b(?:Copy|Move|Remove|New)-Item\b|(?:^|[\s;&|(])(?:cp|mv|rm|touch)\s', re.I | re.M)
STATE_SHELL_WRITE = re.compile(r'sed\s+-i|write_text|write_bytes|set-content|add-content|out-file|open\([^)]*[\'"][wa]',
                               re.I)
ADD_CMD = re.compile(r'state\.py["\']?\s+add\b')
JOURNAL = ('STATE.md', 'HISTORY.md')
ENTRY = re.compile(r'^- \d{4}-\d{2}-\d{2}\b')
KINDS = re.compile(r'^(done|decision|problem|dropped|сделано|решение|проблема|снято):\s*\S', re.I)
LIVE = os.environ.get('AGENT_STATE_LIVE') or os.path.join(os.path.expanduser('~'), '.agent-state', 'live')
ALIVE = dt.timedelta(minutes=90)    # a beacon is live while its chat moved within 90 minutes
GC = dt.timedelta(hours=24)         # older beacons are deleted

STATE_TEMPLATE = """# State of {name}
Only what is true now, at most 40 lines. Done work goes to HISTORY.md: `{add}`.

## Now
-

## Next step
1.

## Decisions in force
-

## Open problems
- None.
"""
HISTORY_HEADER = ('# Journal of {name}\n\nAppend only, one line per event: '
                  '"- YYYY-MM-DD HH:MM · <agent> · <branch> · done|decision|problem|dropped: ...".\n\n')


# ---------- project folder and git without processes ----------
def git_dir(cwd):
    """(checkout root, its .git dir or worktree gitdir, shared .git dir) or None."""
    p = os.path.abspath(cwd)
    while True:
        g = os.path.join(p, '.git')
        if os.path.isdir(g):
            return p, g, g
        if os.path.isfile(g):
            try:
                with open(g, encoding='utf-8') as f:
                    m = re.match(r'gitdir:\s*(.+)', f.read().strip())
            except OSError:
                m = None
            if m:
                gd = os.path.normpath(os.path.join(p, m.group(1).strip()))
                common = gd
                try:
                    with open(os.path.join(gd, 'commondir'), encoding='utf-8') as f:
                        common = os.path.normpath(os.path.join(gd, f.read().strip()))
                except OSError:
                    pass
                return p, gd, common
        up = os.path.dirname(p)
        if up == p:
            return None
        p = up


def git_info(cwd):
    """(checkout root, branch); ('', '-') outside git."""
    g = git_dir(cwd) if cwd else None
    if not g:
        return '', '-'
    try:
        with open(os.path.join(g[1], 'HEAD'), encoding='utf-8') as f:
            head = f.read().strip()
    except OSError:
        return g[0], '-'
    return g[0], head[16:] if head.startswith('ref: refs/heads/') else head[:8]


def nearest_state(p):
    """Nearest folder at or above p that has a STATE.md (stops at the home folder)."""
    home = os.path.normcase(os.path.expanduser('~'))
    p = os.path.abspath(p)
    while True:
        if os.path.isfile(os.path.join(p, 'STATE.md')):
            return p
        up = os.path.dirname(p)
        if up == p or os.path.normcase(p) == home:
            return None
        p = up


def folder(cwd):
    """Project folder: nearest STATE.md above cwd; a worktree elsewhere maps to the same place in the main checkout."""
    p = os.path.abspath(cwd or os.getcwd())
    g = git_dir(p)
    if g and os.path.basename(g[2]).lower() == '.git' and not same(g[2], os.path.join(g[0], '.git')):
        main = os.path.dirname(g[2])  # linked worktree: look in the main checkout, at the same relative place
        d = nearest_state(os.path.join(main, os.path.relpath(p, g[0])))
        if d and inside(d, main):
            return d
    return nearest_state(p)


def read(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return None


def over(text):
    """(lines, chars) when STATE.md does not fit under the cap; None when it fits."""
    body = (text or '').rstrip('\n')
    lines = body.split('\n') if body else []
    if len(lines) > CAP_LINES or len(body) + 1 > CAP_CHARS:
        return len(lines), len(body)
    return None


def capped(text, path):
    """STATE.md cut to the cap: the chat's context does not grow even if the file does."""
    lines = text.rstrip('\n').split('\n')
    out, size = [], 0
    for line in lines:
        if len(out) >= CAP_LINES or size + len(line) + 1 > CAP_CHARS:
            break
        out.append(line)
        size += len(line) + 1
    if len(out) < len(lines):
        if not out and lines:
            out.append(lines[0][:CAP_CHARS - 200] + ' ...')
        out.append(f'... not shown: the file has {len(lines)} lines and {len(text)} chars, the cap is {CAP_LINES} lines '
                   f'and {CAP_CHARS} chars. Full file: {path}. Move done and stale items to HISTORY.md, keep only "now".')
    return '\n'.join(out)


def glossaries(d):
    """The semantic layer: the nearest GLOSSARY.md above the project (shared words) and the project's own."""
    out = []
    p = os.path.dirname(os.path.abspath(d))
    home = os.path.normcase(os.path.expanduser('~'))
    while True:
        g = os.path.join(p, 'GLOSSARY.md')
        if os.path.isfile(g):
            out.append(g)
            break
        up = os.path.dirname(p)
        if up == p or os.path.normcase(p) == home:
            break
        p = up
    own = os.path.join(d, 'GLOSSARY.md')
    if os.path.isfile(own):
        out.append(own)
    return out


def history_tail(path):
    text = read(path)
    if not text:
        return ''
    rows = [x for x in text.split('\n') if ENTRY.match(x)]
    return '\n'.join(rows[-HISTORY_TAIL:])


# ---------- beacons ----------
def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace('Z', '+00:00'))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def beacon_path(agent, session):
    return os.path.join(LIVE, re.sub(r'[^\w.-]', '_', f'{agent}-{session}')[:120] + '.json')


def beacons(now=None):
    """All beacons; deletes those older than a day and stray temp files."""
    now = now or now_utc()
    out = []
    try:
        entries = list(os.scandir(LIVE))
    except OSError:
        return out
    for e in entries:
        if not e.is_file():
            continue
        try:
            if e.name.endswith('.tmp'):
                if time.time() - e.stat().st_mtime > 3600:
                    os.remove(e.path)
                continue
            if not e.name.endswith('.json'):
                continue
            with open(e.path, encoding='utf-8') as f:
                b = json.load(f)
            seen = parse_time(b.get('seen'))
            if not seen or now - seen > GC:
                os.remove(e.path)
                continue
            b['_seen'] = seen
            out.append(b)
        except (OSError, ValueError):
            continue
    return out


def beacon_write(agent, session, d, cwd, prompt=None, edits=None, now=None):
    if not session:
        return None
    now = now or now_utc()
    path = beacon_path(agent, session)
    old = {}
    try:
        with open(path, encoding='utf-8') as f:
            old = json.load(f)
    except (OSError, ValueError):
        pass
    checkout, branch = git_info(cwd)
    b = {'agent': agent, 'session': session, 'folder': d, 'cwd': cwd, 'checkout': checkout, 'branch': branch,
         'prompt': prompt if prompt is not None else old.get('prompt', ''),
         'edits': edits if edits is not None else old.get('edits', []),
         'started': old.get('started') or now.isoformat(timespec='seconds'), 'seen': now.isoformat(timespec='seconds')}
    try:
        os.makedirs(LIVE, exist_ok=True)
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(b, f, ensure_ascii=False)
        for _ in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: a neighbour is reading the file right now
                time.sleep(0.02)
        else:
            os.remove(tmp)
    except OSError:
        pass
    return b


def same(a, b):
    return bool(a) and bool(b) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def neighbours(d, session, checkout, now=None):
    """Text about other live chats of this project ('' when none)."""
    now = now or now_utc()
    rows, shared = [], 0
    live = [b for b in beacons(now) if b.get('session') != session and same(b.get('folder'), d)
            and now - b['_seen'] <= ALIVE]
    live.sort(key=lambda b: b['_seen'], reverse=True)
    for b in live:
        here = same(b.get('checkout'), checkout)
        shared += here
        if len(rows) >= 5:
            continue
        bits = [b.get('agent') or '?', f"branch {b.get('branch') or '-'}",
                'same checkout' if here else f"checkout {b.get('checkout') or b.get('cwd') or '?'}",
                'last turn ' + b['_seen'].astimezone().strftime('%H:%M')]
        if b.get('prompt'):
            bits.append(f"\"{b['prompt']}\"")
        if b.get('edits'):
            bits.append('edited: ' + ', '.join(b['edits'][:5]))
        rows.append('- ' + ', '.join(bits))
    if not live:
        return ''
    more = f' (and {len(live) - len(rows)} more)' if len(live) > len(rows) else ''
    text = [f'Other chats are working on this project right now{more}:'] + rows
    if shared:
        text.append('You share a checkout with a neighbour: before editing files, move into your own git worktree '
                    '(EnterWorktree), or you will overwrite each other. Reading and questions are fine here.')
    text.append(f'STATE.md and HISTORY.md are shared by the whole project: journal via `{ADD}`, STATE.md only by '
                f'small Edits.')
    return '\n'.join(text)


# ---------- SessionStart ----------
def session_start(d, data=None):
    data = data or {}
    sp, hp = os.path.join(d, 'STATE.md'), os.path.join(d, 'HISTORY.md')
    text = read(sp)
    body = capped(text, sp) if text else 'STATE.md is missing: create it before you finish.'
    tail = history_tail(hp)
    parts = []
    for gp in glossaries(d):
        parts += [f'Glossary ({gp}) — use these words, add a new word only with the owner\'s yes:',
                  capped(read(gp) or '', gp), '']
    parts += [f'Project state ({sp}):', body]
    if tail:
        parts += ['', f'Last lines of {hp}:', tail]
    session, cwd = data.get('session_id'), data.get('cwd') or ''
    if session:
        b = beacon_write('claude', session, d, cwd)
        near = neighbours(d, session, (b or {}).get('checkout', ''))
        if near:
            parts += ['', near]
    parts += ['', f'Finished a piece of work: one journal line with `{ADD}` (or "decision:", "problem:", "dropped:"; '
                  f'time and branch are added for you, no need to read HISTORY.md). Edit STATE.md only in small Edits, '
                  f'when "now", the next step or the open problems changed; at most {CAP_LINES} lines.']
    return '\n'.join(parts)


# ---------- Stop ----------
def tail_records(transcript):
    """Last transcript records (at most TAIL_BYTES from the end), oldest first; None when there is no transcript."""
    try:
        size = os.path.getsize(transcript)
    except (OSError, TypeError, ValueError):
        return None
    start = max(0, size - TAIL_BYTES)
    with open(transcript, 'rb') as f:
        f.seek(start)
        lines = f.read().decode('utf-8', 'replace').split('\n')
    if start:
        lines = lines[1:]
    recs = []
    for line in lines:
        try:
            recs.append(json.loads(line))
        except ValueError:
            pass
    return recs


def stamp(r):
    return parse_time(r.get('timestamp'))


def inside(path, d):
    n, r = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(d))
    return n == r or n.startswith(r.rstrip(os.sep) + os.sep)


def slash(s):
    """One spelling of a path for comparison: c:/users/... (from C:\\, C:/ and /c/)."""
    s = s.replace('\\', '/').lower()
    return re.sub(r'(^|[\s"\'=(])/([a-z])/', r'\1\2:/', s)


ELSEWHERE = re.compile(r'(?:^|[\s;&|(])(?:cd|pushd|Set-Location|sl)\s|[A-Za-z]:[\\/]|(?:^|[\s"\'=(])/[a-z]/|~[\\/]', re.I)


def shell_edit(cmd, d, cwd):
    """A shell write into the project: the command names the project path, or writes in it without cd elsewhere."""
    if not SHELL_WRITE.search(cmd):
        return False
    if slash(d).rstrip('/') + '/' in slash(cmd) + '/':
        return True
    return inside(cwd, d) and not ELSEWHERE.search(cmd)


def journal_shell(cmd):
    return bool(ADD_CMD.search(cmd)) or (any(j in cmd for j in JOURNAL) and bool(SHELL_WRITE.search(cmd)))


def scan(recs, d, cwd):
    """Walk back to this chat's last journal write or reminder. Returns (project edits since then, its time or None)."""
    edits = []
    for r in reversed(recs):
        content = (r.get('message') or {}).get('content')
        if r.get('type') == 'user' and r.get('isMeta') and MARK in json.dumps(content, ensure_ascii=False):
            return edits, stamp(r)
        if r.get('type') != 'assistant' or not isinstance(content, list):
            continue
        here = r.get('cwd') or cwd
        for b in reversed(content):
            if not isinstance(b, dict) or b.get('type') != 'tool_use':
                continue
            name, inp = b.get('name'), b.get('input') or {}
            if name in EDIT_TOOLS:
                p = str(inp.get('file_path') or inp.get('notebook_path') or '')
                if not p or not inside(p, d):
                    continue
                if os.path.basename(p) in JOURNAL:
                    return edits, stamp(r)
                edits.append(p)
            elif name in SHELL_TOOLS:
                cmd = str(inp.get('command') or '')
                if journal_shell(cmd):
                    return edits, stamp(r)
                if shell_edit(cmd, d, here):
                    edits.append('(shell write) ' + cmd.strip().split('\n')[0][:80])
    return edits, None


def human(r):
    """A user turn (or a system insert in its place), not a tool result."""
    if r.get('type') != 'user' or r.get('isMeta'):
        return False
    c = (r.get('message') or {}).get('content')
    return isinstance(c, str) or (isinstance(c, list) and not any(
        isinstance(b, dict) and b.get('type') == 'tool_result' for b in c))


def last_prompt(recs):
    """Start of the user's last message (not a tool result or a system insert), up to 100 chars."""
    for r in reversed(recs):
        if not human(r):
            continue
        c = (r.get('message') or {}).get('content')
        if isinstance(c, list):
            c = ' '.join(b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text')
        if not isinstance(c, str):
            continue
        # system inserts (<task-notification>, <system-reminder>, ...) dropped whole; pasted text kept without tags
        c = re.sub(r'<([\w-]+)(?:\s[^>]*)?>.*?</\1>', lambda m: m.group(0) if m.group(1).startswith('pasted') else ' ',
                   c, flags=re.S)
        c = ' '.join(re.sub(r'<[^>]{1,80}>', ' ', c).split())
        if c:
            return c[:100]
    return ''


def edited_files(recs, d):
    """Up to 10 project files this chat edited most recently (relative to the project)."""
    out = []
    for r in reversed(recs):
        content = (r.get('message') or {}).get('content')
        if r.get('type') != 'assistant' or not isinstance(content, list):
            continue
        for b in reversed(content):
            if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('name') in EDIT_TOOLS:
                p = str((b.get('input') or {}).get('file_path') or '')
                if p and inside(p, d):
                    rel = os.path.relpath(os.path.abspath(p), d).replace('\\', '/')
                    if rel not in out:
                        out.append(rel)
                        if len(out) >= 10:
                            return out
    return out


def decide(recs, d, cwd, now):
    edits, anchor = scan(recs, d, cwd)
    if not edits:
        return None
    if anchor and now - anchor < QUIET:
        return None
    files = list(dict.fromkeys(os.path.basename(e) if not e.startswith('(') else e for e in reversed(edits)))
    shown = ', '.join(files[:3]) + (f' and {len(files) - 3} more' if len(files) > 3 else '')
    return {'decision': 'block', 'reason': (
        f'You edited project files ({shown}) and {MARK}. Add one: `{ADD}` (time and branch are added for you, '
        f'no need to read HISTORY.md). Edit STATE.md in small Edits only if "now", the next step or the open problems '
        f'changed; at most {CAP_LINES} lines. Then stop. This chat will not be asked again for an hour.')}


def touched_state(recs, d, cwd):
    """Did the chat change this project's STATE.md during the current turn (after the last user message)?"""
    sp = os.path.join(d, 'STATE.md')
    for r in reversed(recs):
        if human(r):
            return False
        content = (r.get('message') or {}).get('content')
        if r.get('type') != 'assistant' or not isinstance(content, list):
            continue
        here = r.get('cwd') or cwd
        for b in content:
            if not isinstance(b, dict) or b.get('type') != 'tool_use':
                continue
            inp = b.get('input') or {}
            if b.get('name') in EDIT_TOOLS:
                p = str(inp.get('file_path') or '')
                if p and same(os.path.abspath(p), sp):
                    return True
            elif b.get('name') in SHELL_TOOLS:
                cmd = str(inp.get('command') or '')
                if 'STATE.md' in cmd and (SHELL_WRITE.search(cmd) or STATE_SHELL_WRITE.search(cmd)) \
                        and (slash(d).rstrip('/') + '/' in slash(cmd) or inside(here, d)):
                    return True
    return False


def overflow(recs, d, cwd):
    """Reminder text when the chat changed STATE.md this turn and it is over the cap; '' otherwise."""
    size = over(read(os.path.join(d, 'STATE.md')))
    if not size or not touched_state(recs, d, cwd):
        return ''
    return (f'STATE.md is now {size[0]} lines and {size[1]} chars, over the cap ({CAP_LINES} lines, {CAP_CHARS} chars): '
            f'the next chat will not see its tail. Shorten it now with small Edits: done work as a journal line '
            f'(`{ADD}`), stale items removed; keep only "now", the next step and the main open problems.')


def stop(d, data, active=False):
    recs = tail_records(data.get('transcript_path'))
    if recs is None:
        return None
    cwd = data.get('cwd') or ''
    if data.get('session_id'):
        beacon_write('claude', data['session_id'], d, cwd, last_prompt(recs), edited_files(recs, d))
    if active:
        return None  # stop_hook_active: never send the chat back twice in a row
    res = decide(recs, d, cwd, now_utc())
    big = overflow(recs, d, cwd)
    if big:
        return {'decision': 'block', 'reason': big + (' ' + res['reason'] if res else ' Then stop.')}
    return res


# ---------- commands ----------
class Busy(Exception):
    pass


def locked_append(path, line, header):
    """Append a line under a lock file, so parallel chats never lose lines."""
    locks = os.path.join(LIVE, 'locks')
    os.makedirs(locks, exist_ok=True)
    lock = os.path.join(locks, hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode()).hexdigest()[:16] + '.lock')
    deadline = time.monotonic() + 15
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError):
            try:
                if time.time() - os.path.getmtime(lock) > 30:  # left behind by a crashed process
                    os.remove(lock)
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise Busy(f'journal busy for more than 15 seconds (lock {lock})')
            time.sleep(0.02)
    try:
        with open(path, 'ab+') as f:
            f.seek(0, 2)
            data = b''
            if f.tell() == 0:
                data = header.encode('utf-8')
            else:
                f.seek(-1, 2)
                if f.read(1) != b'\n':
                    data = b'\n'
            f.seek(0, 2)
            f.write(data + (line + '\n').encode('utf-8'))
    finally:
        os.close(fd)
        try:
            os.remove(lock)
        except OSError:
            pass


def add(text, agent='claude', d=None, cwd=None, now=None):
    cwd = os.path.abspath(cwd or os.getcwd())
    d = d or folder(cwd)
    if not d:
        raise ValueError(f'no project (STATE.md) above {cwd}: run from the project, pass --folder, or run init')
    text = ' '.join(str(text).split())
    if not text:
        raise ValueError('empty journal line')
    if not KINDS.match(text):
        text = 'done: ' + text
    branch = git_info(cwd if inside(cwd, d) or folder(cwd) == d else d)[1]
    t = (now or dt.datetime.now()).strftime('%Y-%m-%d %H:%M')
    line = f'- {t} · {agent} · {branch} · {text}'
    hp = os.path.join(d, 'HISTORY.md')
    locked_append(hp, line, HISTORY_HEADER.format(name=os.path.basename(d)))
    return hp, line


def init(cwd=None):
    """Create STATE.md and HISTORY.md at the repo root (or in cwd outside git). Existing files are kept."""
    cwd = os.path.abspath(cwd or os.getcwd())
    d = git_info(cwd)[0] or cwd
    made = []
    for name, text in (('STATE.md', STATE_TEMPLATE), ('HISTORY.md', HISTORY_HEADER)):
        p = os.path.join(d, name)
        if not os.path.exists(p):
            with open(p, 'w', encoding='utf-8', newline='\n') as f:
                f.write(text.format(name=os.path.basename(d), add=ADD))
            made.append(p)
    return d, made


def cli(argv):
    import argparse
    ap = argparse.ArgumentParser(prog='state.py', description='Shared project state for AI coding agents.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    i = sub.add_parser('init', help='create STATE.md and HISTORY.md in this repo')
    i.add_argument('--cwd')
    a = sub.add_parser('add', help='append a line to the project journal (HISTORY.md)')
    a.add_argument('text', nargs='+')
    a.add_argument('--agent', default='claude')
    a.add_argument('--folder')
    a.add_argument('--cwd')
    b = sub.add_parser('beacon', help='write a beacon for an agent without hooks and print its neighbours')
    b.add_argument('--agent', required=True)
    b.add_argument('--session', required=True)
    b.add_argument('--cwd', required=True)
    b.add_argument('--folder')
    b.add_argument('--prompt')
    b.add_argument('--edits')
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass
    if args.cmd == 'init':
        d, made = init(args.cwd)
        print(f'{d}: ' + (', '.join(os.path.basename(m) for m in made) + ' created' if made else 'already set up'))
        return 0
    if args.cmd == 'add':
        try:
            hp, line = add(' '.join(args.text), args.agent, args.folder, args.cwd)
        except (ValueError, Busy, OSError) as e:
            print(f'state.py add: {e}', file=sys.stderr)
            return 2
        print(f'{hp}: {line}')
        return 0
    d = args.folder or folder(args.cwd)
    if not d:
        print(f'state.py beacon: no project (STATE.md) above {args.cwd}', file=sys.stderr)
        return 2
    edits = [x for x in (args.edits or '').split(',') if x] if args.edits is not None else None
    beacon_write(args.agent, args.session, d, os.path.abspath(args.cwd), args.prompt, edits)
    print(neighbours(d, args.session, git_info(args.cwd)[0]) or 'no neighbours')
    return 0


def main():
    if len(sys.argv) > 1:
        sys.exit(cli(sys.argv[1:]))
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    cwd = data.get('cwd') or os.getcwd()
    d, event = folder(cwd), data.get('hook_event_name') or ''
    if not d:
        return
    if event == 'SessionStart':
        print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': session_start(d, data)}}))
    elif event == 'Stop':
        out = stop(d, data, active=bool(data.get('stop_hook_active')))
        if out:
            print(json.dumps(out))


if __name__ == '__main__':
    main()
