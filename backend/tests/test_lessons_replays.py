"""Replay the historical failure patterns as controlled scenarios.

These examples document lessons, not assertions that production implements the remedies.
"""
import re
import subprocess
import sys


def test_replay_claude_print_permission_mode_is_ignored():
    def simulated_cli(args):
        return '--dangerously-skip-permissions' in args
    assert not simulated_cli(['-p', 'task', '--permission-mode', 'bypassPermissions'])
    assert simulated_cli(['-p', 'task', '--dangerously-skip-permissions'])


def test_replay_codex_stdin_requires_eof():
    result = subprocess.run([sys.executable, '-c', 'import sys; sys.stdin.read(); print("done")'],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.strip() == 'done'


def test_replay_quota_transcript_is_not_error():
    lines = [('transcript', 'previous output: quota exceeded'), ('error', 'connection failed')]
    assert not any('quota exceeded' in line for source, line in lines if source == 'error')
    lines.append(('error', 'quota exceeded'))
    assert any('quota exceeded' in line for source, line in lines if source == 'error')


def test_replay_ci_requires_exact_head_and_pytest_result():
    def verified(revision, head, output):
        return revision == head and bool(re.search(r'(?m)^=+\s*\d+ passed(?:,.*?)?\s*=+\s*$', output))
    assert not verified('old', 'head', '=== 10 passed ===')
    assert not verified('head', 'head', 'build passed')
    assert verified('head', 'head', '=== 10 passed ===')


def test_replay_failed_fetch_stops_setup():
    calls = []
    def setup(fetch):
        if not fetch():
            raise RuntimeError('fetch failed')
        calls.append('start agent')
    try:
        setup(lambda: False)
    except RuntimeError:
        pass
    assert calls == []
    setup(lambda: True)
    assert calls == ['start agent']
