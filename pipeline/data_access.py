"""
Resolve declared data paths against the local drive or the R2 bucket.

``config/data_paths.yaml`` names files on the ``/mnt/d`` workstation drive. Off
that workstation the same data lives in the Cloudflare R2 bucket ``artemis-r2``,
so a declared path that is missing locally is not necessarily missing — it may
just be remote. This module performs that second lookup, letting callers ask
"is this data reachable?" and "give me a local copy" without knowing which side
answered.

Two mappings, both declared in the ``r2:`` block of ``data_paths.yaml``:

    /mnt/d/<folder>/<rel> ->  r2:artemis-r2/data/<renames[folder]>/<rel>
    <repo>/data/<rel>     ->  r2:artemis-r2/data/Artemis_data/<rel>

The bucket is grouped by role (ADR 0007), so ``r2.renames`` maps every drive folder to
its group (``TreeMap-2022`` -> ``sources/treemap/TreeMap-2022``); the longest matching
key wins. The second mapping holds the repository's gitignored ``data/`` tree
(pipeline interim and processed outputs) under ``Artemis_data/``.

Credentials come from the ``RCLONE_CONFIG_R2_*`` environment variables or from an
``rclone.conf`` remote; nothing here reads, stores, or logs a secret. Where rclone
and both of those are absent — a bare CI runner, a fresh clone — every lookup
reports "unavailable" and callers fall back to what they did before (tests skip).

Environment:
    ARTEMIS_R2_FALLBACK=0       disable remote lookups entirely
    ARTEMIS_R2_MAX_FETCH_MB=N   per-file download cap (default 512)

Usage:
    from pipeline import data_access

    data_access.exists("/mnt/d/RDS-2025-0045/Data/US_forest_ownership.tif")
    local = data_access.ensure_local("data/regions/fl/hydrography.gpkg")
    shp_dir = data_access.ensure_local_dir("/mnt/d/tl_2022_us_state")
"""

import json
import logging
import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# One of the two ways rclone learns the remote: all three set, or an rclone.conf
# section named for it (see r2_available).
REQUIRED_ENV_VARS = (
    "RCLONE_CONFIG_R2_ACCESS_KEY_ID",
    "RCLONE_CONFIG_R2_SECRET_ACCESS_KEY",
    "RCLONE_CONFIG_R2_ENDPOINT",
)

DEFAULT_MAX_FETCH_MB = 512
CACHE_DIR = "r2_cache"

_STAT_TIMEOUT_S = 60
_FETCH_TIMEOUT_S = 900


class RemoteFetchTooLarge(RuntimeError):
    """A requested object exceeds the per-file download cap.

    Raised rather than returned so that pointing this module at, say, the 30 GB
    CONUS TreeMap raster fails loudly instead of looking like absent data.
    """


@lru_cache(maxsize=1)
def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


@lru_cache(maxsize=1)
def data_paths() -> dict:
    with open(repo_root() / "config" / "data_paths.yaml") as fh:
        return yaml.safe_load(fh)


def under_data_root(path, data_root: Path | None) -> Path:
    """A path declared on the drive (``/mnt/d``), moved under ``data_root`` when given.

    ``data_root`` stands in for the drive, e.g. ``data/r2_cache``, which mirrors its layout.
    """
    if data_root is None:
        return Path(path)
    return Path(data_root) / Path(path).relative_to(data_paths()["drive"])


@lru_cache(maxsize=1)
def r2_available() -> bool:
    """Whether remote lookups can be attempted at all.

    Checks configuration only — no network call — so this stays cheap enough to
    guard every lookup. A configured-but-unreachable bucket surfaces later, as a
    failed rclone call that callers treat as "not found".
    """
    if os.environ.get("ARTEMIS_R2_FALLBACK", "1") == "0":
        return False
    if shutil.which("rclone") is None:
        logger.debug("R2 fallback off: rclone not on PATH")
        return False
    cfg = data_paths().get("r2")
    if cfg is None:
        return False
    if all(os.environ.get(name) for name in REQUIRED_ENV_VARS):
        return True
    # The environment variables are one way to define the remote; an rclone.conf
    # section is the other, and a workstation is likelier to use that.
    proc = _run(["rclone", "listremotes"], _STAT_TIMEOUT_S)
    configured = proc is not None and f"{cfg['remote']}:" in proc.stdout.split()
    if not configured:
        logger.debug("R2 fallback off: no '%s' remote in env or rclone.conf", cfg["remote"])
    return configured


def _as_path(path) -> Path:
    """Absolutize a declared path; repo-relative paths resolve against the root."""
    p = Path(path)
    return p if p.is_absolute() else repo_root() / p


def _relative_to(path: Path, base: Path) -> Path | None:
    try:
        return path.relative_to(base)
    except ValueError:
        return None


def remote_url(path) -> str | None:
    """The rclone URL for a declared path, or None when it maps nowhere.

    Only paths under the configured drive or under the repository's ``data/``
    tree have a counterpart in the bucket; anything else returns None.
    """
    cfg = data_paths().get("r2")
    if cfg is None:
        return None
    base = f"{cfg['remote']}:{cfg['bucket']}/{cfg['prefix']}"
    absolute = _as_path(path)

    rel = _relative_to(absolute, Path(data_paths()["drive"]))
    if rel is not None:
        return "/".join([base, *_renamed(rel, cfg.get("renames", {}), Path())])

    rel = _relative_to(absolute, repo_root() / "data")
    if rel is not None:
        default = Path(cfg["repo_data_prefix"])
        return "/".join([base, *_renamed(rel, cfg.get("repo_data_renames", {}), default)])

    return None


def _renamed(rel: Path, renames: dict[str, str], default: Path) -> tuple[str, ...]:
    """Bucket parts for ``rel``: the longest matching ``renames`` key wins, else ``default/rel``."""
    for source in sorted(renames, key=lambda key: len(Path(key).parts), reverse=True):
        tail = _relative_to(rel, Path(source))
        if tail is not None:
            return (renames[source], *tail.parts)
    return (*default.parts, *rel.parts)


def _run(argv: list[str], timeout_s: int) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("rclone call failed (%s): %s", exc.__class__.__name__, argv[:2])
        return None


def stat(path) -> dict | None:
    """rclone metadata for the file behind a declared path, or None if absent.

    ``rclone lsjson --stat`` answers for a missing key with a synthetic directory
    entry (``IsDir`` true, empty ``Name``) because S3 has no real directories, so
    a genuine hit is identified by ``IsDir`` being false.
    """
    url = remote_url(path)
    if url is None or not r2_available():
        return None
    proc = _run(["rclone", "lsjson", "--stat", url], _STAT_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return None
    try:
        meta = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return None if meta.get("IsDir", True) else meta


def list_remote(path) -> list[str]:
    """Names directly under the remote counterpart of a directory path.

    Directory names come back with a trailing slash, as rclone reports them.
    Empty when the prefix does not exist — S3 cannot tell the two apart.
    """
    url = remote_url(path)
    if url is None or not r2_available():
        return []
    proc = _run(["rclone", "lsf", "--max-depth", "1", url], _STAT_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line]


def _remote_dir_exists(path) -> bool:
    """Whether the remote counterpart is a non-empty prefix (a directory)."""
    return bool(list_remote(path))


def exists(path) -> bool:
    """Whether the data is reachable at all — on the drive or in the bucket.

    Cheap: a hit in the bucket is confirmed from metadata, nothing is downloaded.
    Handles both files and directory-shaped datasets (``.gdb``, parcel folders).
    """
    if _as_path(path).exists():
        return True
    return stat(path) is not None or _remote_dir_exists(path)


def cache_path(path) -> Path:
    """Where a fetched copy of a drive path is staged, under gitignored data/."""
    absolute = _as_path(path)
    rel = _relative_to(absolute, Path(data_paths()["drive"])) or Path(absolute.name)
    return repo_root() / "data" / CACHE_DIR / rel


def ensure_local(path, dest: Path | None = None, max_fetch_mb: int | None = None) -> Path | None:
    """Return a local path holding this data, downloading from R2 if needed.

    Returns the declared path when it already exists, the destination when a
    download succeeds, and None when the data is reachable from neither source.
    Repository ``data/`` paths default to fetching in place (that is where the
    code that reads them looks); drive paths land under ``data/r2_cache/``.

    Raises RemoteFetchTooLarge when the object exceeds the cap — an oversize
    file is a caller mistake, not missing data, and should not look like one.
    """
    absolute = _as_path(path)
    if absolute.exists():
        return absolute

    if dest is None:
        in_repo_data = _relative_to(absolute, repo_root() / "data") is not None
        dest = absolute if in_repo_data else cache_path(absolute)
    dest = Path(dest)
    if dest.exists():
        return dest

    meta = stat(path)
    if meta is None:
        return None

    cap_mb = max_fetch_mb or int(os.environ.get("ARTEMIS_R2_MAX_FETCH_MB", DEFAULT_MAX_FETCH_MB))
    size_mb = meta["Size"] / 1_000_000
    if size_mb > cap_mb:
        raise RemoteFetchTooLarge(_too_large_message(remote_url(path), dest, size_mb, cap_mb))

    dest.parent.mkdir(parents=True, exist_ok=True)
    logger.info("fetching %s (%.1f MB) -> %s", remote_url(path), size_mb, dest)
    partial = _partial(dest)
    proc = _run(["rclone", "copyto", remote_url(path), str(partial)], _FETCH_TIMEOUT_S)
    if proc is None or proc.returncode != 0 or not partial.is_file():
        logger.warning("fetch failed: %s", (proc.stderr.strip() if proc else "no output"))
        partial.unlink(missing_ok=True)
        return None
    os.replace(partial, dest)       # only a whole copy ever takes the destination's name
    return dest


def _too_large_message(url: str, dest: Path, size_mb: float, cap_mb: int) -> str:
    return (
        f"{url} is {size_mb:,.0f} MB, over the {cap_mb} MB cap. Raise it with "
        f"ARTEMIS_R2_MAX_FETCH_MB, or fetch it once by hand:\n"
        f"    rclone copyto {url} {dest}"
    )


def ensure_local_dir(path, dest: Path | None = None, max_fetch_mb: int | None = None) -> Path | None:
    """Return a local directory holding this data, mirroring it from R2 if needed.

    The directory-shaped counterpart of `ensure_local`, for datasets that are only
    usable whole: a shapefile needs its .shx/.dbf/.prj siblings, a .gdb is a folder
    of tables. Sized before transfer against the same cap, which applies here to
    the directory total.
    """
    absolute = _as_path(path)
    if absolute.exists():
        return absolute

    if dest is None:
        in_repo_data = _relative_to(absolute, repo_root() / "data") is not None
        dest = absolute if in_repo_data else cache_path(absolute)
    dest = Path(dest)
    if dest.exists():
        return dest

    url = remote_url(path)
    if url is None or not _remote_dir_exists(path):
        return None

    proc = _run(["rclone", "size", "--json", url], _STAT_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return None
    total_mb = json.loads(proc.stdout).get("bytes", 0) / 1_000_000
    cap_mb = max_fetch_mb or int(os.environ.get("ARTEMIS_R2_MAX_FETCH_MB", DEFAULT_MAX_FETCH_MB))
    if total_mb > cap_mb:
        raise RemoteFetchTooLarge(_too_large_message(url, dest, total_mb, cap_mb).replace("copyto", "copy"))

    dest.parent.mkdir(parents=True, exist_ok=True)
    logger.info("mirroring %s (%.1f MB) -> %s", url, total_mb, dest)
    partial = _partial(dest)
    proc = _run(["rclone", "copy", url, str(partial)], _FETCH_TIMEOUT_S)
    if proc is None or proc.returncode != 0 or not partial.is_dir():
        logger.warning("mirror failed: %s", (proc.stderr.strip() if proc else "no output"))
        shutil.rmtree(partial, ignore_errors=True)
        return None
    partial.rename(dest)            # a failed or interrupted mirror never looks complete
    return dest


def _partial(dest: Path) -> Path:
    """A sibling to download into, renamed onto ``dest`` only once the copy succeeded.

    >>> _partial(Path("/x/a.gdb")).name.startswith("a.gdb.partial-")
    True
    """
    return dest.with_name(f"{dest.name}.partial-{os.getpid()}")


def nested_candidates(folder: Path, name: str | None = None) -> list[Path]:
    """Where a mirrored folder's dataset may sit: in it, or one same-named level down.

    Some folders are stored in R2 one level deeper than declared
    (``sources/boundaries/X.gdb/X.gdb/...``), so a mirror of ``X.gdb`` holds ``X.gdb/X.gdb``.
    ``name`` is a file inside the dataset (a shapefile's ``.shp``); without it the folder
    itself is the dataset (a ``.gdb``).

    >>> [str(p) for p in nested_candidates(Path("/c/a.gdb"))]
    ['/c/a.gdb', '/c/a.gdb/a.gdb']
    >>> [str(p) for p in nested_candidates(Path("/c/shp_dir"), "x.shp")]
    ['/c/shp_dir/x.shp', '/c/shp_dir/shp_dir/x.shp']
    """
    folder = Path(folder)
    levels = [folder, folder / folder.name]
    return [lvl / name for lvl in levels] if name else levels


def unavailable_reason(path) -> str:
    """A skip/error message explaining which lookups were tried and failed."""
    if not r2_available():
        return (
            f"{path} not present and the R2 fallback is unavailable "
            "(needs rclone plus RCLONE_CONFIG_R2_* credentials)"
        )
    url = remote_url(path)
    if url is None:
        return f"{path} not present, and it is under neither the data drive nor the repo's data/"
    reason = f"{path} not on the data drive and not in R2 ({url})"
    # A remote can exist with only RCLONE_CONFIG_R2_TYPE/PROVIDER set — as it does in
    # the Docker image — so a lookup can fail for want of keys rather than data.
    if not all(os.environ.get(n) for n in REQUIRED_ENV_VARS):
        reason += "; no R2 keys in the environment, so this may be an auth failure rather than a miss"
    return reason
