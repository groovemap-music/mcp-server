"""Behaviour of the history secret scan in `just secret-scan`.

`git log` prints no diff for a merge by default, so gitleaks never saw content that exists only because of a
merge commit. The recipe names `--diff-merges=separate`; these tests run its real `gitleaks git` line, taken from
the Justfile, against throwaway repositories holding a synthetic token that is assembled at run time.
"""

import secrets
import shlex
import string
import subprocess
from pathlib import Path

import pytest


JUSTFILE = Path(__file__).resolve().parent.parent / "Justfile"


def scan_command() -> list[str]:
    """Return the Justfile's `gitleaks git` line, split into arguments."""
    lines = [line.strip() for line in JUSTFILE.read_text().splitlines() if line.strip().startswith("gitleaks git ")]
    assert len(lines) == 1, lines
    return shlex.split(lines[0])


def synthetic_token() -> str:
    """Build a GitHub-token-shaped string at run time, so no scanner finds it in this file."""
    alphabet = string.ascii_letters + string.digits
    return "gh" + "p_" + "".join(secrets.choice(alphabet) for _ in range(36))


def git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],  # noqa: S607
        check=True,
        capture_output=True,
    )


def commit(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("one\n")
    commit(tmp_path, "first")
    return tmp_path


def leaks(repo: Path) -> bool:
    """Run the recipe's scan; True when gitleaks reports a finding."""
    result = subprocess.run([*scan_command(), "--exit-code", "7"], cwd=repo, capture_output=True, text=True)  # noqa: S603
    assert result.returncode in {0, 7}, result.stderr
    return result.returncode == 7


def merge_with_extra_file(repo: Path, name: str, token: str) -> None:
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "b.txt").write_text("two\n")
    commit(repo, "side work")
    git(repo, "checkout", "-q", "main")
    (repo / "c.txt").write_text("three\n")
    commit(repo, "main work")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    (repo / name).write_text(f"token = {token}\n")
    commit(repo, "merge side")


def test_a_clean_history_passes(repo: Path):
    merge_with_extra_file(repo, "ok.txt", "nothing-here")
    assert not leaks(repo)


def test_a_token_added_only_in_a_merge_commit_and_later_removed_fails(repo: Path):
    merge_with_extra_file(repo, "secret.txt", synthetic_token())
    (repo / "secret.txt").unlink()
    commit(repo, "remove it")
    assert leaks(repo)


def test_a_token_added_in_an_ordinary_commit_and_later_removed_fails(repo: Path):
    (repo / "secret.txt").write_text(f"token = {synthetic_token()}\n")
    commit(repo, "add")
    (repo / "secret.txt").unlink()
    commit(repo, "remove")
    assert leaks(repo)


def test_a_token_on_another_branch_fails(repo: Path):
    git(repo, "checkout", "-q", "-b", "other")
    (repo / "secret.txt").write_text(f"token = {synthetic_token()}\n")
    commit(repo, "add on other")
    git(repo, "checkout", "-q", "main")
    assert leaks(repo)
