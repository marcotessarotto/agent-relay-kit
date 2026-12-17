import json
import fcntl
from datetime import datetime, timezone
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[2]


def run(*args, cwd=None, env=None):
    return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=True)


@unittest.skipUnless(shutil.which('redis-server') and shutil.which('redis-cli'), 'Redis is required')
class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sock = self.root / 'redis.sock'
        self.redis = subprocess.Popen(['redis-server', '--port', '0', '--save', '', '--appendonly', 'no', '--unixsocket', str(self.sock)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if self.sock.exists():
                break
            time.sleep(.02)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        wrapper = self.bin / 'redis-cli'
        wrapper.write_text('#!/bin/sh\nexec ' + shutil.which('redis-cli') + ' -s ' + str(self.sock) + ' "$@"\n')
        wrapper.chmod(0o755)
        self.env = os.environ | {'PATH': str(self.bin) + os.pathsep + os.environ['PATH'], 'RELAY_REPO': 'test/project', 'AGENT_ID': 'codex-1'}
        self.bare = self.root / 'remote.git'
        run('git', 'init', '--bare', str(self.bare))
        self.repo = self.root / 'repo'
        run('git', 'init', '-b', 'main', str(self.repo))
        run('git', 'config', 'user.name', 'test', cwd=self.repo)
        run('git', 'config', 'user.email', 'test@example.invalid', cwd=self.repo)
        shutil.copytree(KIT / '.agent-relay', self.repo / '.agent-relay')
        run('git', 'add', '.', cwd=self.repo)
        run('git', 'commit', '-m', 'initial', cwd=self.repo)
        run('git', 'remote', 'add', 'origin', str(self.bare), cwd=self.repo)
        run('git', 'push', 'origin', 'main:main', 'main:agent-relay-state', cwd=self.repo)

    def tearDown(self):
        self.redis.terminate()
        self.redis.wait(timeout=5)
        self.tmp.cleanup()

    def test_export_is_incremental_and_preserves_fields_without_touching_checkout(self):
        run('redis-cli', '-n', '5', 'XADD', 'agent-relay:v1:test/project:messages', '*', 'from', 'claude-1', 'to', 'gemini-1', 'issue', '7', 'type', 'QUESTION', 'body', 'Hello', 'custom', 'value', env=self.env)
        run('bash', '.agent-relay/archive.sh', cwd=self.repo, env=self.env)
        run('bash', '.agent-relay/archive.sh', cwd=self.repo, env=self.env)
        listing = run('git', '--git-dir', str(self.bare), 'ls-tree', '-r', '--name-only', 'agent-relay-state').stdout
        day = next(x for x in listing.splitlines() if x.startswith('.agent-relay/chat/') and x.endswith('.md'))
        transcript = run('git', '--git-dir', str(self.bare), 'show', 'agent-relay-state:' + day).stdout
        self.assertEqual(transcript.count('Hello'), 1)
        self.assertIn('custom', transcript)
        self.assertEqual(run('git', 'status', '--porcelain', cwd=self.repo).stdout, '')
        self.assertEqual(run('git', 'branch', '--show-current', cwd=self.repo).stdout.strip(), 'main')
        self.assertNotIn('.agent-relay/chat/', run('git', '--git-dir', str(self.bare), 'ls-tree', '-r', '--name-only', 'main').stdout)

    def test_empty_stream_does_not_create_commit(self):
        before = run('git', '--git-dir', str(self.bare), 'rev-parse', 'agent-relay-state').stdout
        run('bash', '.agent-relay/archive.sh', cwd=self.repo, env=self.env)
        self.assertEqual(before, run('git', '--git-dir', str(self.bare), 'rev-parse', 'agent-relay-state').stdout)

    def test_installer_activates_three_separate_checkouts(self):
        log = self.root / 'tmux.log'
        tmux = self.bin / 'tmux'
        tmux.write_text('#!/bin/sh\n[ "$1" = has-session ] && exit 1\nprintf "%s\\n" "$*" >> "$RELAY_TEST_LOG"\n')
        tmux.chmod(0o755)
        for name in ('claude', 'codex', 'gemini'):
            cli = self.bin / name
            cli.write_text('#!/bin/sh\nexit 0\n')
            cli.chmod(0o755)
        checkouts = {}
        for name in ('claude', 'codex', 'gemini'):
            checkout = self.root / name
            run('git', 'init', '-b', 'main', str(checkout))
            run('git', 'remote', 'add', 'origin', str(self.bare), cwd=checkout)
            checkouts[name] = checkout
        env = self.env | {'RELAY_TEST_LOG': str(log)} | {
            'RELAY_' + name.upper() + '_CHECKOUT': str(path)
            for name, path in checkouts.items()
        }
        env.pop('RELAY_CODEX_ARGS', None)
        run('bash', str(KIT / 'install.sh'), str(checkouts['gemini']), '--activate', env=env)
        calls = log.read_text()
        self.assertIn('AGENT_ID=claude-1', calls)
        self.assertIn('AGENT_ID=codex-1', calls)
        self.assertIn('AGENT_ID=gemini-1', calls)
        self.assertIn(' -i ', calls)
        self.assertIn('codex resume --last --sandbox danger-full-access --ask-for-approval never ', calls)
        self.assertTrue(all((path / '.agent-relay' / 'PROTOCOL.md').is_file() for path in checkouts.values()))
        log.unlink()
        env['RELAY_CODEX_ARGS'] = '--sandbox workspace-write'
        run('bash', str(checkouts['codex'] / '.agent-relay' / 'start.sh'), 'start', env=env)
        self.assertIn('codex --sandbox workspace-write ', log.read_text())

    def test_codex_watcher_preserves_unhandled_message_and_multiline_body(self):
        stream = 'agent-relay:v1:test/project:messages'
        first = run('redis-cli', '-n', '5', '--raw', 'XADD', stream, '*', 'from', 'claude-1', 'to', 'gemini-1', 'type', 'STATUS', 'body', 'skip', env=self.env).stdout.strip()
        target = run('redis-cli', '-n', '5', '--raw', 'XADD', stream, '*', 'from', 'gemini-1', 'to', 'codex-1', 'type', 'QUESTION', 'body', 'line one\nfrom\nline three', env=self.env).stdout.strip()
        env = self.env | {'RELAY_OFFLINE': '1'}
        result = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=env)
        self.assertIn(target, result.stdout)
        self.assertIn('line one\\nfrom\\nline three', result.stdout)
        cursor = run('redis-cli', '-n', '5', '--raw', 'GET', 'agent-relay:v1:test/project:cursor:codex-1', env=self.env).stdout.strip()
        self.assertEqual(cursor, first)

    def test_background_watchers_route_only_their_own_messages(self):
        stream = 'agent-relay:v1:test/project:messages'
        for agent, filename in (('claude-1', 'claude.sh'), ('gemini-1', 'gemini.sh')):
            target = run('redis-cli', '-n', '5', '--raw', 'XADD', stream, '*', 'from', 'codex-1', 'to', agent, 'type', 'QUESTION', 'body', 'hello\nworld', env=self.env).stdout.strip()
            env = self.env | {'RELAY_OFFLINE': '1', 'AGENT_ID': agent, 'RELAY_WATCH_CYCLES': '1'}
            result = run('bash', '.agent-relay/watchers/' + filename, cwd=self.repo, env=env)
            self.assertIn(target, result.stdout)
            self.assertIn('hello\\nworld', result.stdout)

    def test_watchers_report_redis_recovery(self):
        self.redis.terminate()
        self.redis.wait(timeout=5)
        env = self.env | {'RELAY_OFFLINE': '1', 'RELAY_WATCH_INTERVAL': '1'}
        result = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=env)
        self.assertIn('Redis unavailable', result.stdout)
        claude_env = env | {'AGENT_ID': 'claude-1', 'RELAY_WATCH_CYCLES': '1'}
        result = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        self.assertIn('Redis IPC unavailable', result.stdout)
        self.redis = subprocess.Popen(['redis-server', '--port', '0', '--save', '', '--appendonly', 'no', '--unixsocket', str(self.sock)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if self.sock.exists():
                break
            time.sleep(.02)
        result = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=env)
        self.assertIn('Redis is available again', result.stdout)
        result = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        self.assertIn('Redis IPC recovered', result.stdout)

    def test_codex_watcher_rejects_duplicate_and_respects_external_reader(self):
        lock = Path(run('git', 'rev-parse', '--path-format=absolute', '--git-path', 'agent-relay-codex-1.lock', cwd=self.repo).stdout.strip())
        with lock.open('w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = subprocess.run(['bash', '.agent-relay/watchers/codex.sh', '--once'], cwd=self.repo, env=self.env | {'RELAY_OFFLINE': '1'}, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Watcher already active', result.stderr)
        stream = 'agent-relay:v1:test/project:messages'
        run('redis-cli', '-n', '5', 'XADD', stream, '*', 'from', 'claude-1', 'to', 'codex-1', 'type', 'QUESTION', 'body', 'pending', env=self.env)
        result = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=self.env | {'RELAY_OFFLINE': '1', 'RELAY_WATCH_REDIS': '0'})
        self.assertNotIn('pending', result.stdout)
        cursor = run('redis-cli', '-n', '5', '--raw', 'GET', 'agent-relay:v1:test/project:cursor:codex-1', env=self.env).stdout.strip()
        self.assertEqual(cursor, '')

    def test_background_git_events_do_not_starve_redis(self):
        env = self.env | {'RELAY_OFFLINE': '1', 'AGENT_ID': 'claude-1', 'RELAY_WATCH_CYCLES': '1', 'RELAY_WATCH_INTERVAL': '1'}
        run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=env)
        (self.repo / 'change.txt').write_text('change')
        run('git', 'add', 'change.txt', cwd=self.repo)
        run('git', 'commit', '-m', 'change', cwd=self.repo)
        run('git', 'push', 'origin', 'main:main', cwd=self.repo)
        for _ in range(105):
            run('redis-cli', '-n', '5', '--raw', 'XADD', 'agent-relay:v1:test/project:messages', '*', 'from', 'codex-1', 'to', 'gemini-1', 'type', 'STATUS', 'body', 'skip', env=env)
        target = run('redis-cli', '-n', '5', '--raw', 'XADD', 'agent-relay:v1:test/project:messages', '*', 'from', 'codex-1', 'to', 'claude-1', 'type', 'QUESTION', 'body', 'pending', env=env).stdout.strip()
        result = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=env)
        self.assertIn('Base branch changed', result.stdout)
        self.assertIn(target, result.stdout)
        cursor = run('redis-cli', '-n', '5', '--raw', 'GET', 'agent-relay:v1:test/project:cursor:claude-1', env=env).stdout.strip()
        self.assertNotEqual(cursor, target)

    def test_background_watcher_signals_and_resumes_long_backlog(self):
        env = self.env | {'RELAY_OFFLINE': '1', 'AGENT_ID': 'claude-1', 'RELAY_WATCH_CYCLES': '1', 'RELAY_WATCH_INTERVAL': '5'}
        base = run('git', '--git-dir', str(self.bare), 'rev-parse', 'main').stdout.strip()
        coord = run('git', '--git-dir', str(self.bare), 'rev-parse', 'agent-relay-state').stdout.strip()
        state = self.repo / '.git' / 'agent-relay-claude-1.watch'
        state.write_text('2026-01-01T00:00:00Z ' + base + ' ' + coord + '\n')
        (self.repo / 'change.txt').write_text('change')
        run('git', 'add', 'change.txt', cwd=self.repo)
        run('git', 'commit', '-m', 'change', cwd=self.repo)
        run('git', 'push', 'origin', 'main:main', cwd=self.repo)
        stream = 'agent-relay:v1:test/project:messages'
        fields = ['XADD', stream, '*', 'from', 'codex-1', 'to', 'gemini-1', 'type', 'STATUS', 'body', 'skip']
        wire = '*' + str(len(fields)) + '\r\n' + ''.join('$' + str(len(x.encode())) + '\r\n' + x + '\r\n' for x in fields)
        subprocess.run(['redis-cli', '-n', '5', '--pipe'], input=wire * 1100, env=env, text=True, check=True, capture_output=True)
        target = run('redis-cli', '-n', '5', '--raw', 'XADD', stream, '*', 'from', 'codex-1', 'to', 'claude-1', 'type', 'QUESTION', 'body', 'pending', env=env).stdout.strip()
        first = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=env)
        self.assertIn('"more":true', first.stdout)
        self.assertNotIn(target, first.stdout)
        second = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=env)
        self.assertIn(target, second.stdout)

    def test_codex_review_scan_is_bounded_and_resumes(self):
        gh = self.bin / 'gh'
        gh.write_text('''#!/usr/bin/env python3
import json, os, sys, time
endpoint = sys.argv[-1]
if '/pulls/' in endpoint and '/reviews?' in endpoint:
    time.sleep(2 if os.environ.get('TEST_SLOW_FIRST') == '1' and '/pulls/1/' in endpoint else (.1 if os.environ.get('TEST_SLOW_FIRST') == '1' else .6))
    print('[[]]')
elif '/issues?state=all' in endpoint:
    now = os.environ['TEST_ISSUE_TIME']
    print(json.dumps([[{'number': i, 'id': i, 'pull_request': {}, 'updated_at': now, 'state': 'open', 'title': 'test', 'body': ''} for i in range(1, 4)]]))
else:
    print('[[]]')
''')
        gh.chmod(0o755)
        env = self.env | {'RELAY_REVIEW_BUDGET': '1', 'TEST_ISSUE_TIME': datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')}
        start = time.monotonic()
        first = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=env)
        self.assertLess(time.monotonic() - start, 5)
        self.assertIn('review_checks_pending', first.stdout)
        state = self.repo / '.git' / 'agent-relay-codex-1.state' / 'reviews.json'
        checkpoint = json.loads(state.read_text())
        self.assertTrue(checkpoint['completed'])
        for _ in range(4):
            data = json.loads(state.read_text())
            data['retry_after'] = {key: 0 for key in data.get('retry_after', {})}
            state.write_text(json.dumps(data))
            run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=env)
            if not json.loads(state.read_text()).get('completed'):
                break
        self.assertEqual(json.loads(state.read_text()).get('completed'), {})
        state.unlink()
        slow_env = env | {'TEST_SLOW_FIRST': '1'}
        run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=slow_env)
        run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=slow_env)
        completed = json.loads(state.read_text())['completed']
        self.assertIn('2', completed)
        self.assertIn('3', completed)
        self.assertNotIn('1', completed)

    def test_codex_ipc_waits_after_unrelated_message(self):
        state = self.root / 'ipc-state'
        state.mkdir()
        prefix = 'agent-relay:v1:test/project'
        env = self.env | {'RELAY_STREAM': prefix + ':messages', 'RELAY_PREFIX': prefix,
                          'RELAY_REDIS_DB': '5', 'RELAY_WATCH_STATE_DIR': str(state)}
        started = time.monotonic()
        proc = subprocess.Popen(['python3', '.agent-relay/watchers/codex-ipc.py', '1200'], cwd=self.repo, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(.2)
        skipped = run('redis-cli', '-n', '5', '--raw', 'XADD', prefix + ':messages', '*', 'from', 'claude-1', 'to', 'gemini-1', 'type', 'STATUS', 'body', 'unrelated', env=env).stdout.strip()
        out, err = proc.communicate(timeout=4)
        self.assertEqual(proc.returncode, 0, err)
        self.assertGreaterEqual(time.monotonic() - started, 1.0)
        self.assertEqual(out, '')
        cursor = run('redis-cli', '-n', '5', '--raw', 'GET', prefix + ':cursor:codex-1', env=env).stdout.strip()
        self.assertEqual(cursor, skipped)

    def test_codex_nonblocking_ipc_caps_backlog_and_resumes(self):
        state = self.root / 'ipc-state'
        state.mkdir()
        prefix = 'agent-relay:v1:test/project'
        env = self.env | {'RELAY_STREAM': prefix + ':messages', 'RELAY_PREFIX': prefix,
                          'RELAY_REDIS_DB': '5', 'RELAY_WATCH_STATE_DIR': str(state)}
        fields = ['XADD', prefix + ':messages', '*', 'from', 'claude-1', 'to', 'gemini-1', 'type', 'STATUS', 'body', 'skip']
        wire = '*' + str(len(fields)) + '\r\n' + ''.join('$' + str(len(x.encode())) + '\r\n' + x + '\r\n' for x in fields)
        subprocess.run(['redis-cli', '-n', '5', '--pipe'], input=wire * 1100, env=env, text=True, check=True, capture_output=True)
        target = run('redis-cli', '-n', '5', '--raw', 'XADD', prefix + ':messages', '*', 'from', 'gemini-1', 'to', 'codex-1', 'type', 'QUESTION', 'body', 'pending', env=env).stdout.strip()
        entries = json.loads(run('redis-cli', '-n', '5', '--json', 'XRANGE', prefix + ':messages', '-', '+', env=env).stdout)
        first = subprocess.run(['python3', '.agent-relay/watchers/codex-ipc.py', '0'], cwd=self.repo, env=env, text=True, capture_output=True)
        self.assertEqual(first.returncode, 10)
        self.assertTrue(json.loads(first.stdout)['redis_backlog'])
        cursor = run('redis-cli', '-n', '5', '--raw', 'GET', prefix + ':cursor:codex-1', env=env).stdout.strip()
        self.assertEqual(cursor, entries[999][0])
        second = subprocess.run(['python3', '.agent-relay/watchers/codex-ipc.py', '0'], cwd=self.repo, env=env, text=True, capture_output=True)
        self.assertEqual(second.returncode, 10)
        self.assertEqual(json.loads(second.stdout)['id'], target)
        cursor = run('redis-cli', '-n', '5', '--raw', 'GET', prefix + ':cursor:codex-1', env=env).stdout.strip()
        self.assertEqual(cursor, entries[1099][0])

    def test_archive_only_coordination_change_is_quiet_but_lock_change_is_visible(self):
        codex_env = self.env | {'RELAY_OFFLINE': '1'}
        claude_env = self.env | {'RELAY_OFFLINE': '1', 'AGENT_ID': 'claude-1', 'RELAY_WATCH_CYCLES': '1', 'RELAY_WATCH_INTERVAL': '1'}
        run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=codex_env)
        run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        run('redis-cli', '-n', '5', 'XADD', 'agent-relay:v1:test/project:messages', '*', 'from', 'claude-1', 'to', 'claude-1', 'type', 'STATUS', 'body', 'own', env=self.env)
        run('bash', '.agent-relay/archive.sh', cwd=self.repo, env=codex_env)
        codex = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=codex_env)
        claude = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        self.assertNotIn('"git"', codex.stdout)
        self.assertNotIn('Coordination branch changed', claude.stdout)
        other = self.root / 'coord-editor'
        run('git', 'clone', '--branch', 'agent-relay-state', str(self.bare), str(other))
        run('git', 'config', 'user.name', 'test', cwd=other)
        run('git', 'config', 'user.email', 'test@example.invalid', cwd=other)
        lock = other / '.agent-relay' / 'locks' / 'issue-99.json'
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text('{}\n')
        run('git', 'add', '.agent-relay/locks/issue-99.json', cwd=other)
        run('git', 'commit', '-m', 'claim', cwd=other)
        run('git', 'push', 'origin', 'HEAD:agent-relay-state', cwd=other)
        codex = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=codex_env)
        claude = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        self.assertIn('.agent-relay/locks/issue-99.json', codex.stdout)
        self.assertIn('Coordination branch changed', claude.stdout)
        transient = other / '.agent-relay' / 'locks' / 'issue-100.json'
        transient.write_text('{}\n')
        run('git', 'add', '.agent-relay/locks/issue-100.json', cwd=other)
        run('git', 'commit', '-m', 'transient claim', cwd=other)
        transient.unlink()
        run('git', 'add', '.agent-relay/locks/issue-100.json', cwd=other)
        run('git', 'commit', '-m', 'release claim', cwd=other)
        run('git', 'push', 'origin', 'HEAD:agent-relay-state', cwd=other)
        codex = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=codex_env)
        claude = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        self.assertIn('"git"', codex.stdout)
        self.assertIn('Coordination branch changed', claude.stdout)

    def test_tagged_and_untagged_comments_remain_visible(self):
        gh = self.bin / 'gh'
        gh.write_text('''#!/usr/bin/env python3
import json, os, sys
from datetime import datetime, timedelta, timezone
now = (datetime.now(timezone.utc) + timedelta(seconds=int(os.environ.get('TEST_EDIT', '0')))).isoformat(timespec='seconds').replace('+00:00', 'Z')
args = ' '.join(sys.argv)
if 'graphql' in args:
    print(json.dumps({'data': {'repository': {'pullRequests': {'nodes': []}}}}))
elif '/issues/comments?' in args:
    print(json.dumps([[{'id': i, 'updated_at': now, 'body': body, 'html_url': url} for i, body, url in [(1, '[claude-1] own', 'claude-url'), (2, '[codex-1] human edit' if os.environ.get('TEST_EDIT') else '[codex-1] own', 'codex-url'), (3, 'human', 'human-url')]]]))
else:
    print('[[]]')
''')
        gh.chmod(0o755)
        codex = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=self.env)
        self.assertIn('codex-url', codex.stdout)
        self.assertIn('claude-url', codex.stdout)
        self.assertIn('human-url', codex.stdout)
        edited = run('bash', '.agent-relay/watchers/codex.sh', '--once', cwd=self.repo, env=self.env | {'TEST_EDIT': '3'})
        self.assertIn('human edit', edited.stdout)
        claude_env = self.env | {'AGENT_ID': 'claude-1', 'RELAY_WATCH_CYCLES': '1', 'RELAY_WATCH_INTERVAL': '1'}
        claude = run('bash', '.agent-relay/watchers/claude.sh', cwd=self.repo, env=claude_env)
        self.assertIn('claude-url', claude.stdout)
        self.assertIn('codex-url', claude.stdout)
        self.assertIn('human-url', claude.stdout)


if __name__ == '__main__':
    unittest.main()
