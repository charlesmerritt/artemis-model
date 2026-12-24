#!/usr/bin/env bash
# Florida, statewide: the trajectory library, the survey-unit schedule, the outputs and the
# harvest-level scenarios, on the statewide LETO run built from the v4 raster repair.
#
#   experiments/2026-12-22_florida-statewide/run.sh go     # the one command to start it all
#   experiments/2026-12-22_florida-statewide/run.sh status # is a run going, and how far it got
#   experiments/2026-12-22_florida-statewide/run.sh alt    # the alternative scenario(s), after go
#
# Check `status` before a `git pull`: a run that is going keeps the code it started with
# only inside the running process; stages it starts later would pick up the pulled code.
# `go` and `alt` refuse to start while a run is going.
#   experiments/2026-12-22_florida-statewide/run.sh [stage ...]
#
# `alt` schedules the practice-limit scenarios in LIMITS (config/scenarios.yaml,
# axes.practice_limit) against the base run's library and targets, makes their outputs,
# reruns compare, and writes fl_results.json (results_summary.py) for the results page. It
# logs to fl_alt.log, refuses to start with under 30 GB free, and never reruns the base.
#
# `go` runs setup and check, then starts every remaining stage in the background, logging
# to fl_statewide.log in the repository root (watch it with `tail -f fl_statewide.log`).
#
# Stages, in order (default: all): setup check library split schedule outputs scenarios compare.
# Also: limits (the practice-limit scenarios, run by `alt`) and results (fl_results.json).
# `setup` links .env (the R2 keys), fvs/bin and the LETO run from a sibling worktree
# (../artemis-model-*) when this checkout lacks them, else copies the LETO run from R2 and
# builds FVSsn. Every stage exports .env's RCLONE_CONFIG_R2_* keys (never printed), so the
# boundary and county layer come from R2 (config/data_paths.yaml) when the drive lacks them. `library` is
# skipped once its FVS runs are all folded in (FORCE_LIBRARY=1 reruns it). `split` writes
# tpo_owner_groups.csv (federal units to Federal (NF) or Other public, #183), which the
# scheduler needs; it is skipped once the file exists (FORCE_SPLIT=1 remakes it).
# Every stage resumes: `library` from its FVS checkpoints, `schedule` per survey unit from
# each unit's summary hashes, so rerunning after a stop picks up where it left off.
#
# Settings (environment):
#   RUN        run folder           default data/runs/fl_v4_statewide_timberland
#   FVSSN_BIN  the FVSsn binary     default $PWD/fvs/bin/FVSsn
#   WORKERS    processes            default: CPUs - 2
#   RESTARTS   annealing restarts   default 11 (FL5's converged setting)
#   COST_FORM  relative_squared | chi_squared | absolute_squared; default: projection.yaml's
#   LEVELS     harvest levels to schedule besides the base run (config/scenarios.yaml)
#              default "very_low very_high"
#   LIMITS     practice limits for `alt` (config/scenarios.yaml) default "family_no_clearcut"
#   TARGETS    the TPO target table default config/tpo_targets_fl.csv
#   BOUNDARY   USFS boundary gdb   default: config/data_paths.yaml raw.usfs_admin, drive or R2
#
# The base run is the reference level. A scenario reuses the base library: no FVS runs.
set -euo pipefail

SELF="$(realpath "$0")"
cd "${ARTEMIS_REPO:-$(dirname "$SELF")/../..}"
RUN=${RUN:-data/runs/fl_v4_statewide_timberland}
FVSSN_BIN=${FVSSN_BIN:-$PWD/fvs/bin/FVSsn}
WORKERS=${WORKERS:-$(( $(nproc) > 3 ? $(nproc) - 2 : 1 ))}
RESTARTS=${RESTARTS:-11}
LEVELS=${LEVELS:-"very_low very_high"}
LIMITS=${LIMITS:-"family_no_clearcut"}   # practice limits for `alt`, config/scenarios.yaml
TARGETS=${TARGETS:-config/tpo_targets_fl.csv}
COST=()
[[ -n "${COST_FORM:-}" ]] && COST=(--cost-form "$COST_FORM")
export FVSSN_BIN

load_env() {   # export .env's R2 keys for rclone and data_access; nothing is printed
  [[ -f .env ]] || return 0
  set -a; . ./.env; set +a
}
load_env

STAGES=("$@")
[[ ${#STAGES[@]} -eq 0 ]] && STAGES=(setup check library split schedule outputs scenarios compare)
log() { printf '\n[%s] %s\n' "$(date '+%F %T')" "$*"; }
R2_RUN="r2:artemis-r2/data/Artemis_data/runs/$(basename "$RUN")"   # data/index.md: <repo>/data -> Artemis_data/

# Where a declared input is: "local <path>", "r2", "broken <path>" or "missing". $1.. a
# data_paths.yaml key path under raw, e.g. "usfs_admin gdb"; a shapefile is judged by its
# folder, as data_access mirrors it. A local copy must open, in its folder or one same-named
# level down (how R2 stores the USFS gdb): a cached copy that doesn't is
# moved aside (never deleted) so the stage fetches it again from R2; a drive copy that
# doesn't is reported as broken.
input_status() {
  uv run python - "$@" <<'PY'
import sys, time
from pathlib import Path
import pyogrio
from pipeline import data_access as da
node = da.data_paths()["raw"]
for k in sys.argv[1:]:
    node = node[k]
full = Path(node)
folder = full.parent if full.suffix == ".shp" else full
def opens(cand):   # in the folder or one same-named level down, as R2 stores some
    for target in da.nested_candidates(cand, full.name if full.suffix == ".shp" else None):
        try:
            if full.suffix == ".shp":
                pyogrio.read_info(target)
            else:
                pyogrio.list_layers(target)
            return True
        except Exception:
            continue
    return False
cache = da.cache_path(folder)
for cand in (folder, cache):
    if not cand.exists():
        continue
    if opens(cand):
        print("local", cand); break
    if cand == cache:
        aside = cand.with_name(f"{cand.name}.unreadable-{time.strftime('%Y%m%dT%H%M%S')}")
        cand.rename(aside)
        print(f"cached copy {cand} does not open: moved aside to {aside}, to fetch again from R2",
              file=sys.stderr)
        continue
    print("broken", cand); break
else:
    print("r2" if da.r2_available() and da.exists(folder) else "missing")
PY
}

link_env() {   # a sibling's .env, the first that holds the R2 keys
  [[ -e .env ]] && { echo "have .env"; return 0; }
  local d
  for d in ../artemis-model-* ../artemis-model; do
    if [[ -f "$d/.env" ]] && grep -Eq '^[[:space:]]*(export[[:space:]]+)?RCLONE_CONFIG_R2_ACCESS_KEY_ID=' "$d/.env"; then
      ln -s "$(realpath "$d/.env")" .env
      echo "linked .env (R2 keys) from $d"
      return 0
    fi
  done
  echo "no .env with R2 keys here or in ../artemis-model-*"
}

# "ok", or why R2 can't be used: rclone missing, no keys, or the bucket refused or unreachable.
r2_status() {
  command -v rclone >/dev/null || { echo "rclone is not installed"; return; }
  if [[ -z "${RCLONE_CONFIG_R2_ACCESS_KEY_ID:-}" || -z "${RCLONE_CONFIG_R2_SECRET_ACCESS_KEY:-}" \
        || -z "${RCLONE_CONFIG_R2_ENDPOINT:-}" ]] && ! rclone listremotes 2>/dev/null | grep -qx 'r2:'; then
    echo "no R2 keys: no .env with RCLONE_CONFIG_R2_* here or in ../artemis-model-*, and no r2 remote in rclone.conf"
    return
  fi
  local err
  if err=$(timeout 60 rclone lsf --max-depth 1 "r2:artemis-r2/data/sources/boundaries/" 2>&1 >/dev/null); then
    echo ok
  elif grep -qiE "didn't find section|not found in config" <<<"$err"; then
    echo "the r2 remote is not defined: .env needs RCLONE_CONFIG_R2_TYPE and _PROVIDER too"
  elif grep -qiE "AccessDenied|InvalidAccessKeyId|SignatureDoesNotMatch|403|401" <<<"$err"; then
    echo "R2 refused the keys in .env"
  else
    echo "R2 could not be reached (rclone lsf on artemis-r2 failed)"
  fi
}

link_from_sibling() {   # $1 repo-relative path; links the first sibling worktree's copy
  local p=$1 d
  [[ -e "$p" ]] && { echo "have $p"; return 0; }
  for d in ../artemis-model-* ../artemis-model; do
    if [[ -e "$d/$p" ]]; then
      mkdir -p "$(dirname "$p")"
      ln -s "$(realpath "$d/$p")" "$p"
      echo "linked $p from $d"
      return 0
    fi
  done
  return 1
}

build_fvssn() {
  command -v gfortran >/dev/null || { echo "FVSsn needs gfortran first: sudo apt install gfortran"; exit 1; }
  log "building FVSsn (weekly-artifact/2026-08-31/README.md)"
  [[ -d fvs/src ]] || git clone --depth 1 https://github.com/USDAForestService/ForestVegetationSimulator.git fvs/src
  git -C fvs/src submodule update --init --depth 1 volume/NVEL
  sed -i 's/FVSbc_sourceList.txt/FVSsn_sourceList.txt/' fvs/src/bin/CMakeLists.txt
  sed -i 's/-ffpe-trap=invalid,zero,underflow,overflow,denormal/-ffpe-trap=invalid,zero,overflow/' fvs/src/bin/makefile
  make -C fvs/src/bin FVSsn -j"$WORKERS"
  mkdir -p fvs/bin && cp fvs/src/bin/FVSsn fvs/src/bin/FVSsn.so fvs/bin/
}

setup() {
  log "setup"
  link_env
  load_env
  uv sync --frozen --quiet
  if [[ "$FVSSN_BIN" == "$PWD/fvs/bin/FVSsn" ]]; then
    link_from_sibling fvs/bin || build_fvssn
  fi
  if ! link_from_sibling "$RUN"; then
    rclone listremotes 2>/dev/null | grep -qx 'r2:' \
      || { echo "No $RUN nearby and no rclone remote r2: to copy it from"; exit 1; }
    log "copying $R2_RUN (rclone)"
    rclone copy "$R2_RUN" "$RUN" --progress
  fi
}

running() {   # pids of a Florida run still going: the background copies or a pipeline stage
  pgrep -f "fl_statewide_run.sh|fl_alt_run.sh|main.py (library|schedule|schedule-merge|outputs)" \
    | grep -vx "$$" || true
}

refuse_if_running() {
  local pids
  pids=$(running)
  if [ -n "$pids" ]; then
    echo "A Florida run is still going (pids: $(echo $pids)). Leave it to finish."
    echo "See where it is with: $0 status"
    exit 1
  fi
}

status() {   # where the run stands; exits 3 while a run is still going
  local pids done_units total
  pids=$(running)
  if [ -n "$pids" ]; then echo "running: yes (pids: $(echo $pids))"; else echo "running: no"; fi
  done_units=$(ls "$RUN"/schedule/*/summary.json 2>/dev/null | wc -l)
  total=$(uv run python -c "import pandas as pd; t=pd.read_csv('$TARGETS', dtype=str); \
print(t.loc[t['level']=='county','unitcd'].nunique())" 2>/dev/null || echo "?")
  echo "base schedule: $done_units of $total survey units done"
  [ -f "$RUN/plan.csv.gz" ] && echo "base plan: merged" || echo "base plan: not merged yet"
  [ -f "$RUN/outputs/outputs.json" ] && echo "base maps: done" || echo "base maps: not yet"
  local d
  for d in "$RUN"/scenarios/*/; do
    [ -d "$d" ] || continue
    echo "scenario $(basename "$d"): $(ls "$d"schedule/*/summary.json 2>/dev/null | wc -l) units done," \
      "$([ -f "$d/plan.csv.gz" ] && echo merged || echo not merged)," \
      "$([ -f "$d/outputs/outputs.json" ] && echo maps done || echo no maps yet)"
  done
  local f
  for f in fl_statewide.log fl_alt.log; do
    [ -f "$f" ] && { echo "--- last lines of $f"; tail -n 3 "$f"; }
  done
  [ -z "$pids" ] || exit 3
}

go() {
  refuse_if_running
  setup
  check
  local rest=(library split schedule outputs scenarios compare)
  # Run a copy: bash reads a script as it goes, so a `git pull` during the run would
  # change the file under the running stages.
  local copy="$PWD/data/r2_cache/fl_statewide_run.sh"
  mkdir -p "$(dirname "$copy")"
  cp "$SELF" "$copy"
  ARTEMIS_REPO="$PWD" nohup bash "$copy" "${rest[@]}" > fl_statewide.log 2>&1 &
  log "started in the background (pid $!): ${rest[*]}"
  echo "Watch it:  tail -f $PWD/fl_statewide.log"
  echo "If it stops, run the same command again; every stage resumes."
}

check() {
  log "check: $RUN"
  local missing=0
  for f in stands.csv FVS_Data.db leto.json management_units.gpkg; do
    [[ -e "$RUN/$f" ]] || { echo "missing $RUN/$f"; missing=1; }
  done
  [[ -x "$FVSSN_BIN" ]] || { echo "no FVSsn at $FVSSN_BIN (build: weekly-artifact/2026-08-31/README.md)"; missing=1; }
  [[ -f "$TARGETS" ]] || { echo "no target table $TARGETS"; missing=1; }
  if (( missing )); then
    echo "The statewide LETO run is on R2 under Artemis_data/runs/ (data/index.md)."
    echo "Fetch it into $RUN first; nothing else runs until these are present."
    exit 1
  fi
  uv run python - "$RUN" <<'PY'
import json, sys
import pandas as pd
run = sys.argv[1]
s = pd.read_csv(f"{run}/stands.csv", dtype={"unit_id": str, "PLT_CN": str, "county_fips": str})
print(f"{len(s):,} units, {s['acres'].sum():,.0f} ac, {s['county'].nunique()} counties")
print(s.groupby("unit_class")["acres"].sum().round(0).to_string())
print("layout:", json.load(open(f"{run}/leto.json")).get("layout"))
from pathlib import Path
r = Path(run)
if (r / "fvs_cycles.csv.gz").exists() and not (r / "fvs_cycles.parts").exists():
    print("FVS library: done, reused (FORCE_LIBRARY=1 reruns it)")
else:
    print("FVS library: to run")
if (r / "tpo_owner_groups.csv").exists():
    print("federal split: done (tpo_owner_groups.csv)")
PY
  local r2
  r2=$(r2_status)
  if [[ "$r2" == ok ]]; then echo "R2: ok (artemis-r2 answers)"; else echo "R2: $r2"; fi
  if [[ ! -f "$RUN/tpo_owner_groups.csv" ]]; then
    local b
    if [[ -n "${BOUNDARY:-}" ]]; then
      [[ -e "$BOUNDARY" ]] && b="local $BOUNDARY" || b=missing
    else
      b=$(input_status usfs_admin gdb)
    fi
    if [[ "$b" == broken* ]]; then
      echo "federal split: NOT READY. The drive copy ${b#broken } does not open; fix or move it."
      exit 1
    fi
    if [[ "$b" == missing ]]; then
      echo "federal split: NOT READY. The USFS boundary is at"
      echo "  r2:artemis-r2/data/sources/boundaries/BdyAdm_LSRS_AdministrativeForest.gdb,"
      echo "  but R2 can't be used here: $r2."
      case "$r2" in
        rclone*)    echo "  Fix: install rclone (sudo apt install rclone), then run the same command." ;;
        "no R2"*)   echo "  Fix: put the R2 keys (RCLONE_CONFIG_R2_*) in this checkout's .env, then run the same command." ;;
        *defined*)  echo "  Fix: add RCLONE_CONFIG_R2_TYPE=s3 and RCLONE_CONFIG_R2_PROVIDER=Cloudflare to .env." ;;
        *refused*)  echo "  Fix: the keys in .env are wrong or expired; replace them, then run the same command." ;;
        *)          echo "  Fix: check the network and RCLONE_CONFIG_R2_ENDPOINT in .env, then run the same command." ;;
      esac
      exit 1
    fi
    echo "federal split: the split stage will make it; USFS boundary $b"
  fi
  local c
  c=$(input_status counties p010g_shp)
  if [[ "$c" == missing || "$c" == broken* ]]; then
    echo "county layer: not usable (${c}; R2: $r2), so outputs will skip the presentation figures."
    echo "  The maps and tables are still made. Once R2 works, run.sh outputs adds the figures."
  else
    echo "county layer: $c"
  fi
}

library() {
  if [[ -z "${FORCE_LIBRARY:-}" && -f "$RUN/library.csv" && -f "$RUN/fvs_cycles.csv.gz" \
        && ! -d "$RUN/fvs_cycles.parts" ]]; then
    log "library: already built, reusing its FVS runs (FORCE_LIBRARY=1 reruns it)"
    return
  fi
  log "library: $WORKERS workers"
  uv run python main.py library "$RUN" --workers "$WORKERS"
}

split() {
  if [[ -z "${FORCE_SPLIT:-}" && -f "$RUN/tpo_owner_groups.csv" ]]; then
    log "split: $RUN/tpo_owner_groups.csv already made"
    return
  fi
  log "split: federal units to Federal (NF) or Other public"
  uv run python -m pipeline.s3_management.federal_split "$RUN" ${BOUNDARY:+--boundary "$BOUNDARY"}
}

schedule_merge() {   # $1 run folder, $2 targets
  uv run python main.py schedule "$1" --partition survey_unit --targets "$2" \
    --restarts "$RESTARTS" --workers "$WORKERS" "${COST[@]}"
  uv run python main.py schedule-merge "$1" --targets "$2"
}

schedule() {
  log "schedule: base run, $RESTARTS restarts"
  schedule_merge "$RUN" "$TARGETS"
}

outputs() {   # $1 run folder (default the base)
  local dir=${1:-$RUN}
  log "outputs: $dir"
  local figures=canonical
  case "$(input_status counties p010g_shp)" in missing|broken*) figures=none ;; esac
  uv run python main.py outputs "$dir" --rasters all --qa full --figures "$figures"
}

scenarios() {
  for level in $LEVELS; do
    log "scenario: $level"
    uv run python -m pipeline.scenarios prepare "$RUN" --level "$level" --targets "$TARGETS"
    local dir="$RUN/scenarios/$level"
    schedule_merge "$dir" "$dir/targets.csv"
    outputs "$dir"
  done
}

limits() {   # practice-limit scenarios at the reference harvest level (config/scenarios.yaml)
  for lim in $LIMITS; do
    log "scenario: practice limit $lim"
    uv run python -m pipeline.scenarios prepare "$RUN" --limit "$lim" --targets "$TARGETS"
    local dir="$RUN/scenarios/$lim"
    schedule_merge "$dir" "$dir/targets.csv"
    outputs "$dir"
  done
}

compare() {   # the base and every scenario folder that has a merged plan
  local dirs=("$RUN") d
  for d in "$RUN"/scenarios/*/; do [ -f "$d/plan.csv.gz" ] && dirs+=("${d%/}"); done
  log "compare: ${#dirs[@]} runs"
  uv run python -m pipeline.scenarios compare "${dirs[@]}" --out "$RUN/scenario_tradeoffs"
}

results() {   # one small JSON of every finished run's numbers, for the results page
  uv run python "$(dirname "$SELF")/results_summary.py" "$RUN" > fl_results.json
  log "results: $PWD/fl_results.json ($(wc -c < fl_results.json) bytes)"
}

alt() {   # launch the practice-limit scenario(s) in the background; the base is not rerun
  refuse_if_running
  if [ ! -f "$RUN/plan.csv.gz" ] || [ ! -f "$RUN/outputs/outputs.json" ]; then
    echo "The main run hasn't finished (no merged plan or maps in $RUN). Run '$0 go' first."
    exit 1
  fi
  setup
  local free_gb
  free_gb=$(df -Pk "$RUN" | awk 'NR==2 {print int($4/1048576)}')
  echo "free disk under $RUN: ${free_gb} GB (a scenario's maps can take 10-25 GB)"
  if [ "$free_gb" -lt 30 ]; then
    echo "Less than 30 GB free. Free some space, or run with SKIP_DISK_CHECK=1."
    [ "${SKIP_DISK_CHECK:-0}" = 1 ] || exit 1
  fi
  local copy="$PWD/data/r2_cache/fl_alt_run.sh"
  mkdir -p "$(dirname "$copy")"
  cp "$SELF" "$copy"
  cp "$(dirname "$SELF")/results_summary.py" "$(dirname "$copy")/results_summary.py"
  ARTEMIS_REPO="$PWD" nohup bash "$copy" limits compare results > fl_alt.log 2>&1 &
  log "started in the background (pid $!): $LIMITS, then compare and results"
  echo "Watch it:  tail -f $PWD/fl_alt.log"
  echo "If it stops, run the same command again; finished survey units are kept."
}

for stage in "${STAGES[@]}"; do
  case "$stage" in
    go|alt|status|setup|check|library|split|schedule|outputs|scenarios|limits|compare|results) "$stage" ;;
    *) echo "unknown stage: $stage"; exit 2 ;;
  esac
done
log "done: ${STAGES[*]}"
