"""Tests for state.py and state_guard.py. Run: python test_state.py"""
import datetime as dt, json, os, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
LIVE = tempfile.mkdtemp(prefix='agent-state-live-')
os.environ['AGENT_STATE_LIVE'] = LIVE
import state  # noqa: E402
import state_guard  # noqa: E402

NOW = dt.datetime(2026, 12, 10, 20, 0, tzinfo=dt.timezone.utc)


def prompt(text='do it'):
    return {'type': 'user', 'message': {'role': 'user', 'content': text}}


def tool(name, **inp):
    return {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'tool_use', 'name': name, 'input': inp}]}}


def result():
    return {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'ok'}]}}


def at(rec, minutes_ago):
    rec = dict(rec)
    rec['timestamp'] = (NOW - dt.timedelta(minutes=minutes_ago)).isoformat()
    return rec


def fake_git(root, branch='main'):
    os.makedirs(os.path.join(root, '.git'), exist_ok=True)
    with open(os.path.join(root, '.git', 'HEAD'), 'w') as f:
        f.write(f'ref: refs/heads/{branch}\n')


def fake_worktree(main, wt, branch):
    gd = os.path.join(main, '.git', 'worktrees', os.path.basename(wt))
    os.makedirs(gd)
    os.makedirs(wt)
    with open(os.path.join(gd, 'HEAD'), 'w') as f:
        f.write(f'ref: refs/heads/{branch}\n')
    with open(os.path.join(gd, 'commondir'), 'w') as f:
        f.write('../..\n')
    with open(os.path.join(wt, '.git'), 'w') as f:
        f.write(f'gitdir: {gd}\n')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='agent-state-')
        self.d = os.path.join(self.tmp, 'project')
        os.makedirs(self.d)
        fake_git(self.d)
        self.write('STATE.md', '# State\n\n## Now\n- x\n')
        for e in os.scandir(LIVE):
            if e.is_file():
                os.remove(e.path)

    def tearDown(self):
        shutil.rmtree(self.tmp, True)

    def f(self, *parts):
        return os.path.join(self.d, *parts)

    def write(self, name, text):
        with open(self.f(name), 'w', encoding='utf-8') as fh:
            fh.write(text)

    def transcript(self, recs):
        p = os.path.join(self.tmp, 't.jsonl')
        with open(p, 'w', encoding='utf-8') as fh:
            for r in recs:
                fh.write(json.dumps(r, ensure_ascii=False) + '\n')
        return p

    def stop(self, recs, **kw):
        return state.stop(self.d, {'transcript_path': self.transcript(recs), 'cwd': self.d}, **kw)


class Folder(Base):
    def test_nearest_state(self):
        os.makedirs(self.f('src', 'deep'))
        self.assertTrue(state.same(state.folder(self.f('src', 'deep')), self.d))

    def test_no_state_no_project(self):
        other = os.path.join(self.tmp, 'other')
        os.makedirs(other)
        self.assertIsNone(state.folder(other))

    def test_worktree_elsewhere_finds_main_project(self):
        wt = os.path.join(self.tmp, 'elsewhere', 'feature')
        fake_worktree(self.d, wt, 'feature/x')
        self.assertTrue(state.same(state.folder(wt), self.d))
        self.assertEqual(state.git_info(wt)[1], 'feature/x')

    def test_init_creates_files_once(self):
        other = os.path.join(self.tmp, 'repo')
        os.makedirs(os.path.join(other, 'src'))
        fake_git(other)
        d, made = state.init(os.path.join(other, 'src'))
        self.assertTrue(state.same(d, other))
        self.assertEqual(sorted(os.path.basename(m) for m in made), ['HISTORY.md', 'STATE.md'])
        self.assertIsNone(state.over(state.read(os.path.join(other, 'STATE.md'))))
        self.assertEqual(state.init(other)[1], [])


class Cap(Base):
    def test_over_matches_capped(self):
        fits = '- ' + 'x' * (state.CAP_CHARS - 3) + '\n'
        self.assertIsNone(state.over(fits))
        self.assertNotIn('not shown', state.capped(fits, 'S'))
        self.assertIsNotNone(state.over(fits + 'x'))
        self.assertIsNotNone(state.over('- x\n' * (state.CAP_LINES + 1)))
        self.assertIn('not shown', state.capped('- x\n' * 100, 'S'))

    def test_session_start_shows_glossaries(self):
        with open(os.path.join(self.tmp, 'GLOSSARY.md'), 'w', encoding='utf-8') as fh:
            fh.write('# Shared\n- reel: a short vertical video\n')
        self.write('GLOSSARY.md', '# Project\n- take: one recording\n')
        out = state.session_start(self.d)
        self.assertIn('reel: a short vertical video', out)
        self.assertIn('take: one recording', out)
        self.assertLess(out.index('Glossary'), out.index('Project state'))

    def test_session_start_shows_state_and_history(self):
        state.add('done: first', d=self.d, cwd=self.d)
        out = state.session_start(self.d)
        self.assertIn('## Now', out)
        self.assertIn('done: first', out)


class Stop(Base):
    def test_edit_without_journal_blocks(self):
        out = self.stop([prompt(), tool('Edit', file_path=self.f('a.py')), result()])
        self.assertEqual(out['decision'], 'block')
        self.assertIn(state.MARK, out['reason'])

    def test_edit_with_add_passes(self):
        self.assertIsNone(self.stop([prompt(), tool('Edit', file_path=self.f('a.py')), result(),
                                     tool('Bash', command='python state.py add "done: x"'), result()]))

    def test_edit_outside_project_passes(self):
        self.assertIsNone(self.stop([prompt(), tool('Edit', file_path=os.path.join(self.tmp, 'x.py')), result()]))

    def test_shell_write_blocks_read_passes(self):
        self.assertIsNotNone(self.stop([prompt(), tool('Bash', command='echo 1 > out.txt'), result()]))
        self.assertIsNone(self.stop([prompt(), tool('Bash', command='cat a.py | grep x'), result()]))

    def test_quiet_hour_after_journal(self):
        recs = [at(prompt(), 30), at(tool('Bash', command='python state.py add "done: x"'), 20),
                at(tool('Edit', file_path=self.f('a.py')), 10)]
        self.assertIsNone(state.decide(recs, self.d, self.d, NOW))
        recs[1] = at(recs[1], 90)
        self.assertIsNotNone(state.decide(recs, self.d, self.d, NOW))

    def test_active_stop_is_silent(self):
        self.assertIsNone(self.stop([prompt(), tool('Edit', file_path=self.f('a.py'))], active=True))

    def test_bloated_state_this_turn_blocks(self):
        self.write('STATE.md', '# S\n- ' + 'x' * 5000 + '\n')
        out = self.stop([prompt(), tool('Edit', file_path=self.f('STATE.md')), result()])
        self.assertIn('over the cap', out['reason'])
        out = self.stop([prompt(), tool('Bash', command="sed -i 's/a/b/' STATE.md"), result()])
        self.assertIn('over the cap', out['reason'])

    def test_bloated_state_earlier_turn_passes(self):
        self.write('STATE.md', '# S\n- ' + 'x' * 5000 + '\n')
        self.assertIsNone(self.stop([prompt(), tool('Edit', file_path=self.f('STATE.md')), result(),
                                     prompt('next'), tool('Read', file_path=self.f('a.py')), result()]))

    def test_last_prompt_skips_tool_results_and_inserts(self):
        recs = [prompt('<system-reminder>noise</system-reminder> fix the login'), tool('Edit', file_path='x'), result()]
        self.assertEqual(state.last_prompt(recs), 'fix the login')


class Team(Base):
    def test_add_line_format_and_kinds(self):
        hp, line = state.add('fixed  the\nlogin', agent='codex', d=self.d, cwd=self.d)
        self.assertRegex(line, r'^- \d{4}-\d{2}-\d{2} \d{2}:\d{2} · codex · main · done: fixed the login$')
        self.assertTrue(state.add('решение: так', d=self.d, cwd=self.d)[1].endswith('· решение: так'))
        text = state.read(hp)
        self.assertTrue(text.startswith('# Journal of project'))

    def test_add_outside_project_refuses(self):
        other = os.path.join(self.tmp, 'other')
        os.makedirs(other)
        with self.assertRaises(ValueError):
            state.add('x', cwd=other)

    def test_neighbours_and_worktree_hint(self):
        state.beacon_write('claude', 'a', self.d, self.d, 'fix login', ['a.py'], now=NOW)
        text = state.neighbours(self.d, 'b', self.d, now=NOW + dt.timedelta(minutes=5))
        self.assertIn('fix login', text)
        self.assertIn('EnterWorktree', text)
        wt = os.path.join(self.tmp, 'wt')
        fake_worktree(self.d, wt, 'other')
        text = state.neighbours(self.d, 'b', wt, now=NOW + dt.timedelta(minutes=5))
        self.assertIn('fix login', text)
        self.assertNotIn('EnterWorktree', text)
        self.assertEqual(state.neighbours(self.d, 'b', self.d, now=NOW + dt.timedelta(hours=2)), '')

    def test_ten_chats_at_once(self):
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import state\n'
                'for i in range(20): state.add(f"done: chat {sys.argv[3]} line {i}", d=sys.argv[2], cwd=sys.argv[2])')
        procs = [subprocess.Popen([sys.executable, '-c', code, HERE, self.d, str(n)]) for n in range(10)]
        for p in procs:
            self.assertEqual(p.wait(), 0)
        rows = [x for x in state.read(self.f('HISTORY.md')).split('\n') if state.ENTRY.match(x)]
        self.assertEqual(len(rows), 200)

    def test_cli_beacon_prints_neighbours(self):
        state.beacon_write('claude', 'a', self.d, self.d, 'fix login', [])
        out = subprocess.run([sys.executable, os.path.join(HERE, 'state.py'), 'beacon', '--agent', 'codex',
                              '--session', 's1', '--cwd', self.d], capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('fix login', out.stdout)

    def test_hook_session_start_end_to_end(self):
        data = {'hook_event_name': 'SessionStart', 'cwd': self.d, 'session_id': 'e2e'}
        out = subprocess.run([sys.executable, '-I', '-S', os.path.join(HERE, 'state.py')], input=json.dumps(data),
                             capture_output=True, text=True, encoding='utf-8')
        ctx = json.loads(out.stdout)['hookSpecificOutput']['additionalContext']
        self.assertIn('## Now', ctx)


class Guard(Base):
    def test_write_over_journal_denied(self):
        self.assertIsNotNone(state_guard.check('Write', {'file_path': self.f('STATE.md'), 'content': 'x'}))
        state.add('done: x', d=self.d, cwd=self.d)
        self.assertIsNotNone(state_guard.check('Write', {'file_path': self.f('HISTORY.md'), 'content': 'x'}))

    def test_small_edit_passes_growing_over_cap_denied(self):
        e = {'file_path': self.f('STATE.md'), 'old_string': '- x', 'new_string': '- y'}
        self.assertIsNone(state_guard.check('Edit', e))
        e['new_string'] = '- ' + 'y' * 5000
        self.assertIn('over the cap', state_guard.check('Edit', e))
        self.assertIsNotNone(state_guard.check('MultiEdit', {'file_path': e['file_path'], 'edits': [e]}))

    def test_shortening_edit_passes_even_over_cap(self):
        self.write('STATE.md', '# S\n- ' + 'x' * 5000 + '\n- old\n')
        self.assertIsNone(state_guard.check('Edit', {'file_path': self.f('STATE.md'), 'old_string': '- old\n',
                                                     'new_string': ''}))

    def test_other_files_pass(self):
        self.assertIsNone(state_guard.check('Write', {'file_path': self.f('a.py'), 'content': 'x' * 9000}))
        other = os.path.join(self.tmp, 'other')
        os.makedirs(other)
        self.assertIsNone(state_guard.check('Write', {'file_path': os.path.join(other, 'HISTORY.md'), 'content': 'x'}))

    def test_hook_output_end_to_end(self):
        data = {'tool_name': 'Write', 'tool_input': {'file_path': self.f('STATE.md'), 'content': 'x'}}
        out = subprocess.run([sys.executable, '-I', '-S', os.path.join(HERE, 'state_guard.py')],
                             input=json.dumps(data), capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(json.loads(out.stdout)['hookSpecificOutput']['permissionDecision'], 'deny')


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(LIVE, True)
