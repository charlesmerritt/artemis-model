"""The Rust kernels build themselves, are never stale, and give LETO's stands to the last cell."""

import shutil
import subprocess

import numpy as np
import pytest

from pipeline import leto_ca, native
from pipeline.native import Backend, KernelsUnavailable
from pipeline.s3_management.annealer import SearchBackend

built = pytest.mark.skipif(not native.available(), reason="no Rust kernels and no cargo")


@pytest.fixture
def fresh(monkeypatch):
    """`load` and `available` as a new process would run them."""
    monkeypatch.setattr(native, "load", native.functools.cache(native.load.__wrapped__))
    monkeypatch.setattr(native, "available", native.functools.cache(native.available.__wrapped__))


def _county(seed, rows=70, cols=60):
    """Patchy forest with owners, gaps in the data and few distinct sizes, so counts tie often."""
    rng = np.random.default_rng(seed)

    def patches(cell, choices):
        grid = rng.choice(choices, (rows // cell + 1, cols // cell + 1))
        return np.kron(grid, np.ones((cell, cell), dtype=grid.dtype))[:rows, :cols]

    valid = rng.random((rows, cols)) > 0.12
    features = {n: (patches(5, np.arange(0, 90, 7.5)) + rng.normal(0, 6, (rows, cols)))
                for n in ("STDAGE", "BALIVE", "QMD", "TPA")}
    features["BALIVE"][rng.random((rows, cols)) < 0.05] = np.nan
    ownership = np.where(valid, patches(11, np.array([1, 3, 4])), -1).astype(np.int16)
    forest = np.where(valid, patches(6, np.array([141, 161, 503, 607])), 0).astype(np.int32)
    return features, forest, ownership, valid


def _both(county, cfg, similarity=True):
    features, forest, ownership, valid = county
    raw = {"STDAGE": np.nan_to_num(features["STDAGE"])} if similarity else None
    out = []
    for backend in (Backend.PYTHON, Backend.RUST):
        info = {}
        labels = leto_ca.segment(features, forest, ownership, valid, 1.0, cfg, similarity_raw=raw,
                                 info=info, log=lambda *_: None, backend=backend)
        out.append((labels, info))
    return out


SMALL = {"initial_seed_acres": 16.0, "minimum_stand_acres": 9.0, "maximum_stand_acres": 60.0}


@built
@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("cfg", [
    *({"remaining_small_stand_action": a} for a in leto_ca.SmallStandAction),
    {"use_eight_neighbors": True}, {"merge_similar_stands": False},
    {"similar_merge_max_similarity_difference": None, "similar_merge_require_same_fortypcd": False},
    {"similar_merge_similarity_name": "SITE_INDEX"}],      # not supplied, so no gate
    ids=str)
def test_rust_stands_are_the_pythons(seed, cfg):
    (python, info), (rust, rust_info) = _both(_county(seed), {**SMALL, **cfg})

    assert python.max() > 20
    assert rust.dtype == python.dtype and np.array_equal(rust, python)
    assert rust_info == info


@built
def test_rust_stands_match_without_raw_ages_or_without_any_forest():
    features, forest, ownership, valid = _county(5)
    (python, _), (rust, _) = _both((features, forest, ownership, valid), SMALL, similarity=False)
    assert np.array_equal(rust, python)

    one = np.zeros_like(valid)
    one[3, 4] = True
    (python, info), (rust, rust_info) = _both((features, forest, ownership, one), SMALL)
    assert np.array_equal(rust, python) and rust_info == info


def test_a_value_the_kernel_cannot_hold_is_refused_not_wrapped():
    with pytest.raises(OverflowError):
        native.array(np.array([70_000]), np.int16)
    assert native.array(np.array([7], dtype=np.int64), np.int16).tolist() == [7]


@built
def test_a_library_of_other_source_is_rebuilt_even_when_its_file_is_newer(tmp_path):
    crate = tmp_path / "kernels"
    shutil.copytree(native.CRATE, crate, ignore=shutil.ignore_patterns("target"))
    if shutil.which("cargo") is None:
        pytest.skip("no cargo")
    library = crate / "target/release" / native.LIBRARY_NAME
    native.build(crate)
    assert native.is_current(library, crate)

    source = crate / "src/greedy.rs"
    before = source.stat()
    source.write_text(source.read_text() + "\n// changed\n")
    native.os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not native.is_current(library, crate)

    native.build(crate)
    assert native.is_current(library, crate)


def test_without_cargo_auto_runs_the_python_and_an_explicit_rust_refuses(fresh, monkeypatch, tmp_path,
                                                                        caplog):
    monkeypatch.delenv("ARTEMIS_KERNELS", raising=False)
    monkeypatch.setattr(native, "BUILT", tmp_path / "missing.so")
    monkeypatch.setattr(native.shutil, "which", lambda *a, **k: None)

    assert Backend.AUTO.resolve() is Backend.PYTHON
    assert SearchBackend.AUTO.resolve() is SearchBackend.PYTHON
    assert caplog.text.count("rustup.rs") == 1
    for backend in (Backend.RUST, SearchBackend.RUST, SearchBackend.RUST_FAST):
        with pytest.raises(KernelsUnavailable, match="rustup.rs"):
            backend.resolve()


def test_a_failed_build_says_why(fresh, monkeypatch, tmp_path):
    monkeypatch.delenv("ARTEMIS_KERNELS", raising=False)
    monkeypatch.setattr(native, "BUILT", tmp_path / "missing.so")
    monkeypatch.setattr(native, "_cargo", lambda: "cargo")
    monkeypatch.setattr(native.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 1, "", "error: linker `cc` not found"))

    with pytest.raises(KernelsUnavailable, match="linker `cc` not found"):
        native.load()


def test_a_library_named_by_hand_must_be_this_source(fresh, monkeypatch, tmp_path):
    (tmp_path / "old.so").write_bytes(b"artemis-kernels-source:0000000000000000")
    monkeypatch.setenv("ARTEMIS_KERNELS", str(tmp_path / "old.so"))

    with pytest.raises(KernelsUnavailable, match="is not built from"):
        native.load()


def test_a_library_this_machine_cannot_load_is_unavailable(fresh, monkeypatch, tmp_path):
    (tmp_path / "other.so").write_bytes((native.MARK + native.source_digest()).encode())
    monkeypatch.setenv("ARTEMIS_KERNELS", str(tmp_path / "other.so"))

    with pytest.raises(KernelsUnavailable, match="does not load"):
        native.load()
