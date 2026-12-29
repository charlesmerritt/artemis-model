"""The tracked git hooks, run in throwaway repositories with a stand-in ``uv``."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
ZEROS = "0" * 40
UV = """#!/bin/sh
echo "$@" >> "$UV_CALLS"
case "$*" in *pytest*) exit "${UV_PYTEST_EXIT:-0}" ;; esac
"""


class Repo:
    """A one-commit repository holding the hooks, on a PATH with no tool but those the hooks use."""

    def __init__(self, tmp_path: Path):
        self.path, self.calls, self.bin = tmp_path / "repo", tmp_path / "uv-calls", tmp_path / "bin"
        self.path.mkdir()
        self.bin.mkdir()
        for tool in ["bash", "env", "sh", "git", "grep", "dirname"]:
            (self.bin / tool).symlink_to(shutil.which(tool))
        (self.bin / "uv").write_text(UV)
        (self.bin / "uv").chmod(0o755)
        # Outer git state (this suite may itself run inside a hook) and user config stay out.
        self.env = {"PATH": str(self.bin), "HOME": str(tmp_path), "UV_CALLS": str(self.calls),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        for folder in [".githooks", ".claude/hooks"]:
            shutil.copytree(ROOT / folder, self.path / folder)
        (self.path / "code.py").write_text("x = 1\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")

    def git(self, *args: str, check: bool = True, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.path, env=self.env | env, check=check,
                              capture_output=True, text=True)

    def sha(self, ref: str) -> str:
        return self.git("rev-parse", ref).stdout.strip()

    def pre_push(self, *local_shas: str, **env: str) -> subprocess.CompletedProcess:
        lines = "".join(f"refs/heads/b {sha} refs/heads/b {ZEROS}\n" for sha in local_shas)
        return subprocess.run([self.path / ".githooks/pre-push"], cwd=self.path, input=lines,
                              env=self.env | env, capture_output=True, text=True)

    def session_start(self, cwd: Path | None = None) -> subprocess.CompletedProcess:
        where = cwd or self.path
        return subprocess.run([self.path / ".claude/hooks/session-start.sh"], cwd=where,
                              env=self.env | {"CLAUDE_PROJECT_DIR": str(where)},
                              capture_output=True, text=True)

    def suite_ran(self) -> bool:
        return self.calls.exists() and "pytest" in self.calls.read_text()


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_a_clean_push_of_the_checked_out_commit_runs_the_suite(repo):
    result = repo.pre_push(repo.sha("HEAD"))
    assert result.returncode == 0, result.stderr
    assert repo.suite_ran()


def test_a_failing_suite_stops_the_push(repo):
    result = repo.pre_push(repo.sha("HEAD"), UV_PYTEST_EXIT="1")
    assert result.returncode == 1
    assert "tests failed" in result.stderr


@pytest.mark.parametrize("staged", [False, True])
def test_uncommitted_changes_stop_the_push_before_the_suite(repo, staged):
    (repo.path / "code.py").write_text("x = 2\n")
    if staged:
        repo.git("add", "code.py")
    result = repo.pre_push(repo.sha("HEAD"))
    assert result.returncode == 1
    assert "uncommitted changes" in result.stderr
    assert not repo.suite_ran()


def test_the_bypass_skips_the_suite_and_the_clean_tree_rule(repo):
    (repo.path / "code.py").write_text("x = 2\n")
    result = repo.pre_push(repo.sha("HEAD"), ARTEMIS_SKIP_TESTS="1")
    assert result.returncode == 0, result.stderr
    assert not repo.suite_ran()


def test_a_commit_that_is_not_checked_out_goes_through_untested_and_says_so(repo):
    other = repo.sha("HEAD")
    repo.git("commit", "-q", "--allow-empty", "-m", "second")
    result = repo.pre_push(other)
    assert result.returncode == 0, result.stderr
    assert "not checked out" in result.stderr
    assert not repo.calls.exists()      # nor is this checkout's lockfile held against it


def test_the_suite_runs_when_the_checked_out_commit_is_one_of_several(repo):
    other = repo.sha("HEAD")
    repo.git("commit", "-q", "--allow-empty", "-m", "second")
    result = repo.pre_push(repo.sha("HEAD"), other)
    assert result.returncode == 0, result.stderr
    assert repo.suite_ran()
    assert "not checked out" in result.stderr


def test_an_annotated_tag_of_the_checked_out_commit_counts_as_it(repo):
    repo.git("tag", "-a", "v1", "-m", "v1")
    assert repo.pre_push(repo.sha("v1")).returncode == 0
    assert repo.suite_ran()


def test_deleting_a_branch_checks_nothing(repo):
    (repo.path / "code.py").write_text("x = 2\n")
    result = repo.pre_push(ZEROS)
    assert result.returncode == 0, result.stderr
    assert not repo.calls.exists()


def test_a_branch_with_no_commit_yet_can_still_delete_one(repo):
    repo.git("checkout", "-q", "--orphan", "fresh")
    assert repo.pre_push(ZEROS).returncode == 0


def test_a_missing_uv_is_not_reported_as_failing_tests(repo):
    (repo.bin / "uv").unlink()
    result = repo.pre_push(repo.sha("HEAD"))
    assert result.returncode == 1
    assert "uv not found" in result.stderr
    assert "tests failed" not in result.stderr


def test_git_itself_runs_the_hook_on_a_real_push(repo, tmp_path):
    repo.git("init", "-q", "--bare", str(tmp_path / "remote.git"))
    repo.git("config", "core.hooksPath", ".githooks")
    remote = str(tmp_path / "remote.git")
    refused = repo.git("push", remote, "main", check=False, UV_PYTEST_EXIT="1")
    assert refused.returncode != 0
    assert "tests failed" in refused.stderr
    repo.git("push", remote, "main")
    repo.git("push", remote, "main:old")
    repo.calls.unlink()
    repo.git("push", remote, ":old")
    assert not repo.calls.exists()


def test_session_start_turns_the_hooks_on_in_a_local_checkout(repo):
    result = repo.session_start()
    assert result.returncode == 0, result.stderr
    assert repo.git("config", "core.hooksPath").stdout.strip() == ".githooks"
    assert not repo.calls.exists()      # building the environment is for the web only


@pytest.mark.parametrize("spelling", [".githooks/", "{repo}/.githooks"])
def test_session_start_knows_the_tracked_hooks_by_any_path(repo, spelling):
    repo.git("config", "core.hooksPath", spelling.format(repo=repo.path))
    result = repo.session_start()
    assert result.returncode == 0, result.stderr
    assert "will not run" not in result.stderr


def test_session_start_keeps_a_hooks_path_someone_chose(repo):
    repo.git("config", "core.hooksPath", ".husky")
    result = repo.session_start()
    assert result.returncode == 0, result.stderr
    assert repo.git("config", "core.hooksPath").stdout.strip() == ".husky"
    assert ".husky" in result.stderr


def test_session_start_does_not_stop_outside_a_git_checkout(repo, tmp_path):
    folder = tmp_path / "exported"
    folder.mkdir()
    result = repo.session_start(cwd=folder)
    assert result.returncode == 0, result.stderr
    assert "not a git checkout" in result.stderr
