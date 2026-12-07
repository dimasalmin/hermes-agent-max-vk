from pathlib import Path
import os
import subprocess
import sys

import pytest

from scripts.publication_commit_metadata import allowed, audit


@pytest.mark.parametrize(("name", "email", "expected"), [
    (b"example-user", b"42+example-user@users.noreply.github.com", True),
    (b"example-user", b"example-user@users.noreply.github.com", True),
    (b"Example-User", b"example-user@users.noreply.github.com", True),
    (b"Synthetic Person", b"42+example-user@users.noreply.github.com", False),
    (b"other-account", b"example-user@users.noreply.github.com", False),
    (b"example-user", b"example-user@example.test", False),
    (b"example-user", b"example-user@users.noreply.github.com.example.test", False),
    (b"web-flow", b"noreply@github.com", False),
    (b"example-user", b"example-user@users.noreply.github.com\n", False),
])
def test_allowed_identity(name, email, expected):
    assert allowed(name, email) == expected


def test_clean_tip_does_not_hide_unapproved_ancestor(tmp_path):
    safe = {
        "GIT_AUTHOR_NAME": "example-user", "GIT_AUTHOR_EMAIL": "42+example-user@users.noreply.github.com",
        "GIT_COMMITTER_NAME": "example-user", "GIT_COMMITTER_EMAIL": "42+example-user@users.noreply.github.com",
    }
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", **safe)

    def git(*args, **identity):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args],
                                       env={**env, **identity}, stderr=subprocess.DEVNULL).decode().strip()

    git("init", "--quiet")
    git("commit", "--allow-empty", "--no-gpg-sign", "-m", "Unapproved metadata",
        GIT_AUTHOR_NAME="Synthetic Person", GIT_COMMITTER_EMAIL="private-fixture@example.test")
    bad = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "--no-gpg-sign", "-m", "Clean metadata")
    assert audit(tmp_path, "HEAD") == (2, [(bad, "author"), (bad, "committer")])
    script = Path(__file__).resolve().parents[1] / "scripts/publication_commit_metadata.py"
    result = subprocess.run([sys.executable, "-B", str(script), "--repo", str(tmp_path)], capture_output=True)
    assert result.returncode == 1
    assert b"Synthetic Person" not in result.stdout and b"private-fixture" not in result.stdout
    assert not result.stderr
