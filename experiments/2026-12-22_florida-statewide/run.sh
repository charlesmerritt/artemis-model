#!/usr/bin/env bash
# Florida, statewide: the trajectory library, the survey-unit schedule, the outputs and the
# harvest-level scenarios, on the statewide LETO run built from the v4 raster repair.
#
#   experiments/2026-12-22_florida-statewide/run.sh [stage ...]
#
# Stages, in order (default: all): check library schedule outputs scenarios compare.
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
#   TARGETS    the TPO target table default config/tpo_targets_fl.csv
#
# The base run is the reference level. A scenario reuses the base library: no FVS runs.
set -euo pipefail

cd "$(dirname "$0")/../.."
RUN=${RUN:-data/runs/fl_v4_statewide_timberland}
FVSSN_BIN=${FVSSN_BIN:-$PWD/fvs/bin/FVSsn}
WORKERS=${WORKERS:-$(( $(nproc) > 3 ? $(nproc) - 2 : 1 ))}
RESTARTS=${RESTARTS:-11}
LEVELS=${LEVELS:-"very_low very_high"}
TARGETS=${TARGETS:-config/tpo_targets_fl.csv}
COST=()
[[ -n "${COST_FORM:-}" ]] && COST=(--cost-form "$COST_FORM")
export FVSSN_BIN

STAGES=("$@")
[[ ${#STAGES[@]} -eq 0 ]] && STAGES=(check library schedule outputs scenarios compare)
log() { printf '\n[%s] %s\n' "$(date '+%F %T')" "$*"; }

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
PY
}

library() {
  log "library: $WORKERS workers"
  uv run python main.py library "$RUN" --workers "$WORKERS"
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
  uv run python main.py outputs "$dir" --rasters all --qa full --figures canonical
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

compare() {
  log "compare: base + $LEVELS"
  local dirs=("$RUN")
  for level in $LEVELS; do dirs+=("$RUN/scenarios/$level"); done
  uv run python -m pipeline.scenarios compare "${dirs[@]}" --out "$RUN/scenario_tradeoffs"
}

for stage in "${STAGES[@]}"; do
  case "$stage" in
    check|library|schedule|outputs|scenarios|compare) "$stage" ;;
    *) echo "unknown stage: $stage"; exit 2 ;;
  esac
done
log "done: ${STAGES[*]}"
