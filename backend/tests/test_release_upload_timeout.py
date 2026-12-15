from pathlib import Path

from nightshift.engine import vcs as vcs_module
from nightshift.engine.vcs import SubprocessGitGh


def _capture(monkeypatch):
    seen = {}

    def fake(cmd, timeout_seconds=0, **kwargs):
        seen["timeout"] = timeout_seconds
        return 0, "ok", "", False

    monkeypatch.setattr(vcs_module, "run_subprocess_with_timeout", fake)
    return seen


def test_small_release_keeps_a_generous_minimum(tmp_path, monkeypatch):
    seen = _capture(monkeypatch)
    f = tmp_path / "a.txt"
    f.write_text("x")
    assert SubprocessGitGh().create_github_release("o/r", "t", "t", "n", [f])[0]
    assert seen["timeout"] >= 600


def test_large_apk_gets_time_in_proportion(tmp_path, monkeypatch):
    seen = _capture(monkeypatch)
    f = tmp_path / "big.apk"
    with open(f, "wb") as fh:
        fh.truncate(187 * 1024 * 1024)
    SubprocessGitGh().create_github_release("o/r", "t", "t", "n", [f])
    assert seen["timeout"] > 1500
