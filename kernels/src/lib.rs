//! ARTEMIS hot loops behind a C ABI. `pipeline/s3_management/native_search.py` and
//! `pipeline/native_leto.py` are the ctypes side and own every buffer. `pipeline/native.py` builds
//! this crate, and runs it only when `ARTEMIS_SOURCE` matches the source at hand.
#![allow(clippy::missing_safety_doc, clippy::too_many_arguments)]

pub mod anneal;
pub mod greedy;
pub mod leto;
pub mod pyrandom;

use std::slice::{from_raw_parts as arr, from_raw_parts_mut as arr_mut};

#[no_mangle]
pub static ARTEMIS_SOURCE: &str = concat!("artemis-kernels-source:", env!("ARTEMIS_SOURCE"));

#[no_mangle]
pub unsafe extern "C" fn artemis_search(
    n: usize, n_rows: usize, n_cycles: usize, n_decision: usize, n_counties: usize, n_owners: usize,
    n_options: *const i64, first: *const i64, vol: *const f64, end: *const f64, code: *const i64,
    county: *const i64, owner: *const i64, decision: *const i64,
    w_vol: f64, w_standing: f64, standing_max: f64, use_county: i64, use_owner: i64,
    county_target: *const f64, county_scale: *const f64, owner_target: *const f64,
    owner_scale: *const f64, schedule: *const anneal::Schedule,
    n_seeds: usize, seeds: *const u64, workers: usize, initial: *const i64,
    outcomes: *mut anneal::Outcome, plans: *mut i64,
) {
    let land = anneal::Land {
        n_cycles, stands: anneal::pack(arr(first, n), arr(n_options, n), arr(county, n), arr(owner, n)),
        vol: arr(vol, n_rows * n_cycles), end: arr(end, n_rows), code: arr(code, n_rows),
        decision: arr(decision, n_decision),
    };
    let terms = anneal::Terms {
        w_vol, w_standing, standing_max, use_county: use_county != 0, use_owner: use_owner != 0,
        county_target: arr(county_target, n_counties), county_scale: arr(county_scale, n_counties),
        owner_target: arr(owner_target, n_owners), owner_scale: arr(owner_scale, n_owners),
    };
    anneal::search(&land, &terms, &*schedule, arr(seeds, n_seeds), arr(initial, n), workers,
                   arr_mut(outcomes, n_seeds), arr_mut(plans, n_seeds * n));
}

#[no_mangle]
pub unsafe extern "C" fn artemis_greedy(
    n_events: usize, n_stands: usize, n_cycles: usize, n_counties: usize, n_owners: usize,
    stand: *const i64, cycle: *const i64, volume: *const f64, age: *const f64, county: *const i64,
    owner: *const i64, total: f64, county_budget: *const f64, owner_budget: *const f64,
    fully: *mut u8,
) -> usize {
    let events = greedy::Events {
        stand: arr(stand, n_events), cycle: arr(cycle, n_events), volume: arr(volume, n_events),
        age: arr(age, n_events), county: arr(county, n_events), owner: arr(owner, n_events),
    };
    let budgets = greedy::Budgets {
        total, county: arr(county_budget, n_counties), owner: arr(owner_budget, n_owners),
    };
    greedy::fixed_point(&events, &budgets, n_cycles, arr_mut(fully, n_stands))
}

#[no_mangle]
pub unsafe extern "C" fn artemis_segment(
    rows: usize, cols: usize, n_features: usize, valid: *const u8, forest: *const i32,
    owner: *const i16, features: *const f32, weights: *const f64, forest_weight: f64,
    similarity: *const f64, params: *const leto::Params, order: leto::Order,
    labels: *mut i32,
) -> i64 {
    let size = rows * cols;
    let grid = leto::Grid::new(rows, cols, arr(valid, size), arr(forest, size), arr(owner, size),
                               arr(features, n_features * size), arr(weights, n_features),
                               forest_weight, arr(similarity, size));
    let (result, deleted) = leto::segment(&grid, &*params, order);
    arr_mut(labels, size).copy_from_slice(&result);
    deleted
}
