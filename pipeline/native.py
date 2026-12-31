"""
The Rust kernels (`kernels/`): built when needed, and only ever run from the source at hand.

Every kernel repeats a Python function to the bit, so which of the two runs is a matter of
time alone. `load` compiles the crate (a few seconds, once) when there is no library or it was
built from other source; the library carries a digest of what it was built from. Without
``cargo`` (https://rustup.rs) an ``auto`` backend runs the Python and says so.

    uv run python -m pipeline.native            # build if needed, and report
    uv run python -m pipeline.native --check    # report only

``ARTEMIS_KERNELS`` names a library built elsewhere; it is never rebuilt, and is refused if its
source is not this checkout's.
"""

from __future__ import annotations

import ctypes as C
import functools
import logging
import os
import shutil
import subprocess
import sys
from enum import Enum
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

CRATE = Path(__file__).resolve().parents[1] / "kernels"
LIBRARY_NAME = {"darwin": "libartemis_kernels.dylib", "win32": "artemis_kernels.dll"}.get(
    sys.platform, "libartemis_kernels.so")
BUILT = CRATE / "target/release" / LIBRARY_NAME
MARK = "artemis-kernels-source:"          # before the digest, in the library


class KernelsUnavailable(RuntimeError):
    """The Rust kernels cannot be built here, or are not this checkout's."""


class Backend(Enum):
    """What runs a step that has a kernel. ``python`` and ``rust`` give the same result."""
    AUTO = "auto"            # rust where the kernels are or can be built, else python
    PYTHON = "python"
    RUST = "rust"

    def resolve(self) -> Backend:
        """The one that will run; `KernelsUnavailable` if ``rust`` was asked for and cannot."""
        if self is Backend.AUTO:
            return Backend.RUST if available() else Backend.PYTHON
        if self is Backend.RUST:
            load()
        return self


def source_digest(crate: Path = CRATE) -> str:
    """FNV-1a over the crate's sources, as `kernels/build.rs` computes it."""
    digest = 0xCBF29CE484222325
    for path in [crate / "Cargo.toml", crate / "build.rs", *sorted((crate / "src").glob("*.rs"))]:
        for byte in path.read_bytes():
            digest = (digest ^ byte) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
    return f"{digest:016x}"


def is_current(library: Path, crate: Path = CRATE) -> bool:
    return library.is_file() and (MARK + source_digest(crate)).encode() in library.read_bytes()


def _cargo() -> str:
    home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")) / "bin"
    cargo = shutil.which("cargo") or shutil.which("cargo", path=home)
    if cargo is None:
        raise KernelsUnavailable("no cargo to build the Rust kernels with; install Rust from "
                                 "https://rustup.rs")
    return cargo


def build(crate: Path = CRATE) -> None:
    cargo, manifest = _cargo(), ["--manifest-path", str(crate / "Cargo.toml")]
    log.info("building the Rust kernels (a few seconds, once per version)")
    # cargo trusts file times, which a copied tree may keep: never let it call old source fresh
    for step in (["clean"], ["build", "--release", "--locked"]):
        done = subprocess.run([cargo, *step, *manifest], capture_output=True, text=True)
        if done.returncode:
            raise KernelsUnavailable(f"the Rust kernels did not build:\n{done.stderr[-2000:]}")


@functools.cache
def load() -> C.CDLL:
    override = os.environ.get("ARTEMIS_KERNELS")
    library = Path(override) if override else BUILT
    if not is_current(library):
        if override:
            raise KernelsUnavailable(f"ARTEMIS_KERNELS={override} is not built from {CRATE}")
        build()
        if not is_current(library):
            raise KernelsUnavailable(f"cargo built no {library} from {CRATE}")
    try:
        lib = C.CDLL(str(library))
    except OSError as e:
        raise KernelsUnavailable(f"{library} does not load: {e}") from e
    lib.artemis_search.restype = None
    lib.artemis_greedy.restype = C.c_size_t
    lib.artemis_segment.restype = C.c_int64
    return lib


@functools.cache
def available() -> bool:
    """Whether the kernels can run here, building them if needed; says why once if not."""
    try:
        load()
    except KernelsUnavailable as e:
        log.warning("running the slower Python (same results): %s", e)
        return False
    return True


# ── passing arrays ──────────────────────────────────────────────────────────────────────


def struct(name: str, doubles: list[str], ints: list[str]) -> type[C.Structure]:
    return type(name, (C.Structure,), {"_fields_": [(f, C.c_double) for f in doubles]
                                       + [(f, C.c_int64) for f in ints]})


def array(values, dtype) -> np.ndarray:
    """``values`` as a contiguous ``dtype`` array; `OverflowError` if an integer would change.

    >>> array([1, 40000], np.int16)
    Traceback (most recent call last):
    OverflowError: 1..40000 does not fit int16
    """
    values, dtype = np.asarray(values), np.dtype(dtype)
    if values.size and np.issubdtype(dtype, np.integer) and not np.can_cast(values.dtype, dtype):
        low, high, fits = values.min(), values.max(), np.iinfo(dtype)
        if not fits.min <= low <= high <= fits.max:
            raise OverflowError(f"{low}..{high} does not fit {dtype}")
    return np.ascontiguousarray(values, dtype=dtype)


def pointer(a: np.ndarray) -> C.c_void_p:
    return C.c_void_p(a.ctypes.data)


def size(n: int) -> C.c_size_t:
    return C.c_size_t(n)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if "--check" in sys.argv[1:] and not is_current(BUILT):
            raise KernelsUnavailable("not built yet; the first run that wants them will")
        load()
    except KernelsUnavailable as unavailable:
        sys.exit(f"Rust kernels not ready: {unavailable}")
    print(f"Rust kernels ready ({source_digest()})")
