import json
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


if __name__ == '__main__':
    unittest.main()
