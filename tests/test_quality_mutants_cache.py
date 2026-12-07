"""scripts/quality.py mutate: a stale mutants/ cache must never pass as a mutation run."""

import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "quality", Path(__file__).resolve().parents[1] / "scripts" / "quality.py")
quality = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(quality)


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_pruning_drops_cached_copies_of_python_files_the_repository_no_longer_has(tmp_path):
    root, mutants = tmp_path / "repo", tmp_path / "repo" / "mutants"
    _touch(root / "pipeline" / "kept.py")
    _touch(root / "tests" / "test_kept.py")
    kept = [_touch(mutants / "pipeline" / "kept.py"), _touch(mutants / "pipeline" / "kept.py.meta"),
            _touch(mutants / "tests" / "test_kept.py"), _touch(mutants / "mutmut-stats.json")]
    gone = [_touch(mutants / "pipeline" / "deleted.py"), _touch(mutants / "pipeline" / "deleted.py.meta"),
            _touch(mutants / "tests" / "test_deleted.py")]

    removed = quality.prune_mutants(mutants, root)

    assert sorted(removed) == sorted(p.relative_to(mutants).as_posix() for p in gone)
    assert all(p.exists() for p in kept)
    assert not any(p.exists() for p in gone)


def test_pruning_without_a_cache_does_nothing(tmp_path):
    assert quality.prune_mutants(tmp_path / "mutants", tmp_path) == []


class _FakeMutmut:
    """``subprocess.Popen`` stand-in: writes ``output`` to the run's stdout and exits ``code``."""

    def __init__(self, output: str, code: int):
        self.output, self.code = output, code

    def __call__(self, cmd, *, stdout, **kwargs):
        stdout.write(self.output)
        stdout.flush()
        code = self.code

        class Proc:
            pid = 0

            def wait(self, timeout=None):
                return code

        return Proc()


def test_a_mutmut_run_that_cannot_collect_the_tests_fails_the_job(monkeypatch):
    monkeypatch.setattr(quality.subprocess, "Popen", _FakeMutmut(
        "ERROR collecting a deleted module's test\nFailed to collect list of tests\n", code=1))
    with pytest.raises(SystemExit, match="collect"):
        quality.run_mutmut("pipeline.fake", timeout=None)


def test_a_mutmut_run_with_survivors_still_finishes(monkeypatch):
    monkeypatch.setattr(quality.subprocess, "Popen", _FakeMutmut("3 survived\n", code=1))
    assert quality.run_mutmut("pipeline.fake", timeout=None) is True


def test_a_mutate_run_prunes_the_cache_before_mutating(tmp_path, monkeypatch):
    import argparse

    calls = []
    monkeypatch.setattr(quality, "prune_mutants", lambda mutants, root: calls.append("prune") or [])
    monkeypatch.setattr(quality, "run_mutmut", lambda module, timeout: calls.append(module) or True)
    monkeypatch.setattr(quality, "mutation_statuses", lambda module: {f"{module}.x": "killed"})
    args = argparse.Namespace(rotation=False, changed_since=None, paths=["fake/a.py"], min_score=None,
                              show_survivors=30, summary=tmp_path / "m.md", budget_minutes=None)
    assert quality.cmd_mutate(args) == 0
    assert calls == ["prune", "fake.a"]
