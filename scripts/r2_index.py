"""Regenerate data/index.md from the R2 bucket's object metadata.

The catalog decays: folders appear, grow and move between snapshots. This rebuilds
every measured fact (object counts, sizes, which config key declares each row) and
carries the prose forward.

The split matters. Sizes are facts the bucket answers for; the "what it is"
descriptions are knowledge nobody can rederive from a listing, so they are read
back out of the existing data/index.md and re-emitted against the same folder. A
folder with no description yet is written as TODO rather than guessed at, and a
folder that disappears takes its description with it.

Sections follow the bucket's groups (ADR 0007): one row per item inside a group
(per theme/item under sources/), with the config key that declares a path inside it.
Anything outside the groups is listed as such, old paths an `r2.retired` block keeps
until its delete date (none since 2026-12-09) get their own table, and `r2.renames` is
printed as the drive-to-bucket map.

Usage (rclone reads the R2 keys from the environment, so export .env first):
    set -a; . ./.env; set +a
    uv run python scripts/r2_index.py            # rewrite data/index.md
    uv run python scripts/r2_index.py --check    # exit 1 if it would change
"""

import argparse
import collections
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_PATH = REPO_ROOT / "data" / "index.md"
CONFIG_PATH = REPO_ROOT / "config" / "data_paths.yaml"

sys.path.insert(0, str(REPO_ROOT))
from pipeline import data_access  # noqa: E402

# One listing per top-level folder, in parallel. Neither flag is optional: without
# --fast-list rclone walks prefix by prefix, and without --use-server-modtime it
# sends a HEAD per object to read the mtime — minutes for the bucket instead of ~2 s.
LIST_ARGS = ["lsf", "-R", "--fast-list", "--use-server-modtime", "--format", "pst"]
TIMEOUT_S = 600
WORKERS = 8

TODO = "**TODO** — describe this folder"

# The drive is a Windows volume, so its own bookkeeping rode along in the mirror.
WINDOWS_ARTEFACTS = {"$RECYCLE.BIN", "System Volume Information"}


def rclone(args: list[str]) -> str:
    proc = subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=TIMEOUT_S)
    if proc.returncode != 0:
        raise RuntimeError(f"rclone {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return proc.stdout


def load_config() -> dict:
    with open(CONFIG_PATH) as fh:
        return yaml.safe_load(fh)


def bucket_root(cfg: dict) -> str:
    r2 = cfg["r2"]
    return f"{r2['remote']}:{r2['bucket']}/{r2['prefix']}"


class Folder:
    """Measured state of one top-level bucket folder."""

    def __init__(self, name: str, listing: str):
        self.name = name
        self.files: list[tuple[str, int, str]] = []
        for line in listing.splitlines():
            parts = line.split(";")
            if len(parts) < 3:
                continue
            path, size, modified = ";".join(parts[:-2]), parts[-2], parts[-1]
            if path.endswith("/"):
                continue
            try:
                self.files.append((path, int(size), modified[:10]))
            except ValueError:
                continue

    @property
    def count(self) -> int:
        return len(self.files)

    @property
    def total(self) -> int:
        return sum(size for _, size, _ in self.files)

    @property
    def dates(self) -> tuple[str, str]:
        stamps = sorted(when for _, _, when in self.files)
        return (stamps[0], stamps[-1]) if stamps else ("-", "-")

    @property
    def largest(self) -> list[tuple[str, int]]:
        return [(p, s) for p, s, _ in sorted(self.files, key=lambda f: -f[1])[:3]]

    @property
    def empty_files(self) -> list[str]:
        """Zero-byte objects that are not meant to be zero.

        ArcGIS writes .lock sentinels with no content by design, and Windows drops
        its own bookkeeping into the drive root; listing those would bury the one
        case that matters — a real dataset that uploaded as nothing.
        """
        if self.name in WINDOWS_ARTEFACTS:
            return []
        return [p for p, size, _ in self.files if size == 0 and not p.endswith(".lock")]

    def extensions(self, n: int = 4) -> list[tuple[str, int]]:
        counter = collections.Counter(
            (Path(p).suffix.lower() or "(none)") for p, _, _ in self.files
        )
        return counter.most_common(n)


# The bucket's groups (ADR 0007), in index order: the depth of a catalog row below the
# group folder, the section title, and what the group holds.
GROUPS = {
    "sources": (2, "Sources", "External datasets, as published, filed by theme."),
    "repair": (1, "Raster repair",
               "ARTEMIS's TreeMap and ownership repair. `<artemis-data>/regions/X` and "
               "`<artemis-data>/runs/X` are `repair/regions/X` and `repair/runs/X`."),
    "Artemis_data": (0, "Repository data",
                     "This repo's gitignored `data/` tree, except the paths `r2.repo_data_renames` "
                     "files under `legacy/`."),
    "legacy": (1, "Legacy", "Earlier workflows, kept because code or records cite them."),
    "reference": (1, "Reference", "Papers, figures and survey results."),
    "other-projects": (1, "Other projects", "Data from projects other than ARTEMIS."),
}


# Themes catalogued as one row rather than one per item: LANDFIRE is 37 products and years.
ROLLED_UP = {"sources/landfire"}


def item_of(rel: str) -> str:
    """The catalog row a bucket path (relative to the prefix) belongs to.

    >>> item_of("sources/fia/SQLite_FIADB_ENTIRE/SQLite_FIADB_ENTIRE.db")
    'sources/fia/SQLite_FIADB_ENTIRE'
    >>> item_of("sources/fvs/FVS_SpeciesCrosswalk.xls")
    'sources/fvs/FVS_SpeciesCrosswalk.xls'
    >>> item_of("Artemis_data/runs/x/leto.json")
    'Artemis_data'
    >>> item_of("sources/landfire/LF2001_Dist01_CONUS/Tif/a.tif")
    'sources/landfire'
    >>> item_of("BarkNet 1.0 (Part 1 of 4).zip")
    'BarkNet 1.0 (Part 1 of 4).zip'
    """
    parts = rel.split("/")
    if parts[0] not in GROUPS:
        return parts[0]
    if "/".join(parts[:2]) in ROLLED_UP:
        return "/".join(parts[:2])
    depth = GROUPS[parts[0]][0] + 1
    return "/".join(parts[:depth])


def scan(root: str, names: list[str]) -> list[Folder]:
    """One Folder per catalog row: group folders are split into their items."""
    def one(name: str) -> str:
        return rclone([*LIST_ARGS, f"{root}/{name}"])

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        listings = dict(zip(names, pool.map(one, names)))
    rows: dict[str, list[str]] = collections.defaultdict(list)
    for name, listing in listings.items():
        for line in listing.splitlines():
            parts = line.split(";")
            if len(parts) < 3:
                continue
            path, meta = ";".join(parts[:-2]), ";".join(parts[-2:])
            if path.endswith("/"):
                continue
            rel = f"{name}/{path}"
            item = item_of(rel)
            sub = rel.removeprefix(item + "/") if rel != item else rel.rsplit("/", 1)[-1]
            rows[item].append(f"{sub};{meta}")
    return [Folder(item, "\n".join(lines)) for item, lines in rows.items()]


def top_level(root: str) -> tuple[list[str], list[tuple[str, int]]]:
    """Folder names, and the loose files sitting at the bucket root."""
    dirs = [line.rstrip("/") for line in rclone(["lsf", "--dirs-only", root]).splitlines() if line]
    files = []
    for line in rclone(["lsf", "--files-only", "--format", "ps", root]).splitlines():
        if not line:
            continue
        path, _, size = line.rpartition(";")
        files.append((path, int(size)))
    return sorted(dirs), sorted(files, key=lambda f: -f[1])


def config_keys(cfg: dict) -> dict[str, str]:
    """Catalog row (or root file) -> the data_paths key that declares a path inside it.

    Paths are mapped with the pipeline's own resolver, so a row is attributed exactly as
    data_access will look for it.
    """
    drive = cfg["drive"].rstrip("/")
    root = bucket_root(cfg) + "/"
    found: dict[str, str] = {}

    def walk(node, trail: list[str]):
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, [*trail, key])
        elif isinstance(node, str) and node.startswith(drive + "/"):
            item = item_of(data_access.remote_url(node).removeprefix(root))
            # Keep the shallowest key, so a folder reads as "raw.landfire", not a leaf.
            found.setdefault(item, ".".join(trail[:-1]) or ".".join(trail))

    walk(cfg.get("raw", {}), ["raw"])
    return found


def existing_descriptions() -> dict[str, str]:
    """Row -> prose, recovered from the committed index so it survives a rebuild."""
    if not INDEX_PATH.exists():
        return {}
    descriptions = {}
    row = re.compile(r"^\|\s*`([^`]+)`\s*\|[^|]*\|[^|]*\|\s*(.+?)\s*\|")
    for line in INDEX_PATH.read_text().splitlines():
        match = row.match(line)
        if match:
            name, text = match.group(1).rstrip("/"), match.group(2)
            # A trailing config-key column is regenerated, never carried over.
            text = re.sub(r"\s*\|\s*(`[\w.*]+`|—)\s*$", "", text).strip()
            if text and not text.startswith("**TODO**"):
                descriptions[name] = text
    return descriptions


def gb(size: int) -> str:
    if size >= 1e9:
        return f"{size / 1e9:.2f} GB"
    if size >= 1e6:
        return f"{size / 1e6:.1f} MB"
    return f"{size / 1e3:.0f} KB"


def render(folders: list[Folder], cfg: dict) -> tuple[str, list[str]]:
    keys = config_keys(cfg)
    descriptions = existing_descriptions()
    retired = cfg["r2"].get("retired", {})
    moves = retired.get("moves", {})
    todos: list[str] = []

    def top(f: Folder) -> str:
        return f.name.split("/")[0]

    live = [f for f in folders if top(f) not in moves]
    total_objects = sum(f.count for f in live)
    total_bytes = sum(f.total for f in live)
    retired_bytes = sum(f.total for f in folders if top(f) in moves)

    def describe(name: str) -> str:
        # The leaf fallback carries prose across a move into a group (ADR 0007).
        text = descriptions.get(name) or descriptions.get(name.rsplit("/", 1)[-1])
        if text:
            return text
        todos.append(name)
        return TODO

    def table(group: list[Folder]) -> list[str]:
        out = ["| Folder | Size | Objects | What it is | Key |", "|---|--:|--:|---|---|"]
        for f in sorted(group, key=lambda f: f.name):
            key = f"`{keys[f.name]}`" if f.name in keys else "—"
            out.append(f"| `{f.name}` | {gb(f.total)} | {f.count:,} | {describe(f.name)} | {key} |")
        return out

    lines = [
        f"# R2 bucket index — `{bucket_root(cfg)}`",
        "",
        f"**{total_objects:,} objects, {total_bytes / 1e9:,.0f} GB**, grouped by role "
        "([ADR 0007](../docs/adr/0007-r2-bucket-layout-by-role.md))"
        + (f", plus {retired_bytes / 1e9:,.0f} GB of retired copies" if retired_bytes else "")
        + ". A declared",
        f"`{cfg['drive']}/<folder>` path is found through `r2.renames` in",
        "[`config/data_paths.yaml`](../config/data_paths.yaml) (table at the end), whose header has",
        "the access commands; `pipeline/data_access.py` resolves it against the drive, then here.",
        "",
        f"Generated by [`scripts/r2_index.py`](../scripts/r2_index.py) on {date.today().isoformat()};",
        "every number below is measured. Descriptions are written by hand and carried",
        "across regenerations, so fill in any that say TODO rather than leaving them.",
        "",
    ]
    for group, (_, title, blurb) in GROUPS.items():
        members = [f for f in folders if top(f) == group]
        if members:
            lines += [f"## {title} — `{group}/`", "", blurb, "", *table(members), ""]

    unfiled = [f for f in folders if top(f) not in GROUPS and top(f) not in moves]
    if unfiled:
        lines += [
            "## Not in a group",
            "",
            "Left where another project put it and reads it from.",
            "",
            *table(unfiled),
            "",
        ]

    old = [f for f in folders if top(f) in moves]
    if old:
        lines += [
            f"## Retired paths — delete after {retired['delete_after']}",
            "",
            "Pre-ADR-0007 paths, copied to their group and kept until the date above",
            "(`r2.retired` in `config/data_paths.yaml`). Read the new path.",
            "",
            "| Old path | Size | Objects | Now at |",
            "|---|--:|--:|---|",
            *[f"| {f.name} | {gb(f.total)} | {f.count:,} | `{moves[f.name]}` |"
              for f in sorted(old, key=lambda f: f.name)],
            "",
        ]

    empties = [(f.name, p) for f in folders if top(f) not in moves for p in f.empty_files]
    if empties:
        lines += [
            "## Zero-byte objects",
            "",
            "Listed but carrying no data. Some are legitimately empty — an `__init__.py`,",
            "editor scratch, an ArcGIS index sentinel. A *dataset* here is a failed upload:",
            "",
            *[f"- `{folder}/{path}`" for folder, path in sorted(empties)],
            "",
        ]

    lines += [
        "## Drive to bucket",
        "",
        f"`r2.renames`: where each `{cfg['drive']}` folder or root file lives in the bucket.",
        "",
        "| Drive | Bucket |",
        "|---|---|",
        *[f"| {src} | `{dst}` |" for src, dst in sorted(cfg["r2"]["renames"].items())],
        "",
        "## Refreshing this index",
        "",
        "```bash",
        "set -a; . ./.env; set +a",
        "uv run python scripts/r2_index.py            # rewrite this file",
        "uv run python scripts/r2_index.py --check    # exit 1 if the bucket has drifted",
        "```",
        "",
    ]
    return "\n".join(lines), todos


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="report drift and exit 1 instead of writing")
    args = parser.parse_args()

    cfg = load_config()
    root = bucket_root(cfg)
    names, root_files = top_level(root)
    print(f"scanning {len(names)} folders under {root} ...", file=sys.stderr)
    # A loose file at the root is a row of its own.
    folders = scan(root, names) + [Folder(name, f"{name};{size};-") for name, size in root_files]
    rendered, todos = render(folders, cfg)

    current = INDEX_PATH.read_text() if INDEX_PATH.exists() else ""
    if args.check:
        if rendered == current:
            print("data/index.md is current", file=sys.stderr)
            return 0
        print("data/index.md is stale — re-run without --check", file=sys.stderr)
        return 1

    INDEX_PATH.write_text(rendered)
    print(f"wrote {INDEX_PATH.relative_to(REPO_ROOT)}", file=sys.stderr)
    if todos:
        print(f"{len(todos)} folder(s) need a description: {', '.join(sorted(todos))}",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
