//! `pipeline/s3_management/annealer.py`: `Objective`, `calibrate_t0`, `anneal` and `search`.
//!
//! Every float operation is in the Python's order, so a seed gives the same plan to the bit.

use crate::pyrandom::PyRandom;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

extern "C" {
    fn pow(x: f64, y: f64) -> f64;
}

/// Per-stand fields, together so that a proposal touches one cache line for them.
#[derive(Clone, Copy)]
pub struct Stand {
    first: u32,
    n_options: u32,
    county: u32,
    owner: u32,
}

pub fn pack(first: &[i64], n_options: &[i64], county: &[i64], owner: &[i64]) -> Vec<Stand> {
    (0..first.len())
        .map(|i| Stand {
            first: first[i] as u32,
            n_options: n_options[i] as u32,
            county: county[i] as u32,
            owner: owner[i] as u32,
        })
        .collect()
}

/// Python's `x ** 2` is libm `pow`, which may differ from `x * x` in the last bit.
#[inline(always)]
fn square(x: f64) -> f64 {
    // black_box stops LLVM rewriting pow(x, 2.0) as x * x.
    unsafe { pow(x, std::hint::black_box(2.0)) }
}

pub struct Land<'a> {
    pub n_cycles: usize,
    pub stands: Vec<Stand>,
    pub vol: &'a [f64],
    pub end: &'a [f64],
    pub code: &'a [i64],
    pub decision: &'a [i64],
}

impl Land<'_> {
    #[inline]
    fn vols(&self, i: usize, k: usize) -> &[f64] {
        let s = (self.stands[i].first as usize + k) * self.n_cycles;
        &self.vol[s..s + self.n_cycles]
    }
    #[inline]
    fn standing(&self, i: usize, k: usize) -> f64 {
        self.end[self.stands[i].first as usize + k]
    }
    #[inline]
    fn code_of(&self, i: usize, k: usize) -> i64 {
        self.code[self.stands[i].first as usize + k]
    }
    #[inline]
    fn option_with_code(&self, i: usize, code: i64) -> Option<usize> {
        let f = self.stands[i].first as usize;
        self.code[f..f + self.stands[i].n_options as usize].iter().position(|&c| c == code)
    }
}

pub struct Terms<'a> {
    pub w_vol: f64,
    pub w_standing: f64,
    pub standing_max: f64,
    pub use_county: bool,
    pub use_owner: bool,
    pub county_target: &'a [f64],
    pub county_scale: &'a [f64],
    pub owner_target: &'a [f64],
    pub owner_scale: &'a [f64],
}

struct Objective<'a> {
    land: &'a Land<'a>,
    t: &'a Terms<'a>,
    county_v: Vec<f64>,
    owner_v: Vec<f64>,
    standing_total: f64,
}

impl<'a> Objective<'a> {
    fn new(land: &'a Land<'a>, t: &'a Terms<'a>) -> Self {
        Objective {
            land,
            t,
            county_v: vec![0.0; t.county_target.len() * land.n_cycles],
            owner_v: vec![0.0; t.owner_target.len() * land.n_cycles],
            standing_total: 0.0,
        }
    }

    fn reset(&mut self, choice: &[i64]) {
        self.county_v.fill(0.0);
        self.owner_v.fill(0.0);
        self.standing_total = 0.0;
        let nc = self.land.n_cycles;
        for (i, &k) in choice.iter().enumerate() {
            let s = self.land.stands[i];
            let (c0, o0) = (s.county as usize * nc, s.owner as usize * nc);
            for (c, &v) in self.land.vols(i, k as usize).iter().enumerate() {
                self.county_v[c0 + c] += v;
                self.owner_v[o0 + c] += v;
            }
            self.standing_total += self.land.standing(i, k as usize);
        }
    }

    fn total(&self) -> f64 {
        let nc = self.land.n_cycles;
        let mut cost = 0.0;
        for (on, volume, target, scale) in [
            (self.t.use_county, &self.county_v, self.t.county_target, self.t.county_scale),
            (self.t.use_owner, &self.owner_v, self.t.owner_target, self.t.owner_scale),
        ] {
            if on {
                for (ix, v) in volume.iter().enumerate() {
                    let d = (v - target[ix / nc]) / scale[ix / nc];
                    cost += d * d;
                }
            }
        }
        self.t.w_vol * cost - self.t.w_standing * (self.standing_total / self.t.standing_max)
    }

    #[inline]
    fn delta<const EXACT: bool>(&self, i: usize, old_k: usize, new_k: usize) -> f64 {
        let nc = self.land.n_cycles;
        let (old_v, new_v) = (self.land.vols(i, old_k), self.land.vols(i, new_k));
        let (ci, oi) = (self.land.stands[i].county as usize, self.land.stands[i].owner as usize);
        let cv = &self.county_v[ci * nc..(ci + 1) * nc];
        let ov = &self.owner_v[oi * nc..(oi + 1) * nc];
        let (ct, cs) = (self.t.county_target[ci], self.t.county_scale[ci]);
        let (ot, os) = (self.t.owner_target[oi], self.t.owner_scale[oi]);
        let (mut before, mut after) = (0.0, 0.0);
        if !EXACT {
            // (b - t)^2 - (a - t)^2 with b = a + dv is dv * (2(a - t) + dv): same value up to
            // rounding, no libm call and no branch.
            let (mut by_county, mut by_owner) = (0.0, 0.0);
            for (((o, n), a), b) in old_v.iter().zip(new_v).zip(cv).zip(ov) {
                let dv = n - o;
                by_county += dv * (2.0 * (a - ct) + dv);
                by_owner += dv * (2.0 * (b - ot) + dv);
            }
            if self.t.use_county {
                after += by_county / (cs * cs);
            }
            if self.t.use_owner {
                after += by_owner / (os * os);
            }
        }
        for c in 0..if EXACT { nc } else { 0 } {
            let dv = new_v[c] - old_v[c];
            if dv == 0.0 {
                continue;
            }
            if self.t.use_county {
                before += square((cv[c] - ct) / cs);
                after += square((cv[c] + dv - ct) / cs);
            }
            if self.t.use_owner {
                before += square((ov[c] - ot) / os);
                after += square((ov[c] + dv - ot) / os);
            }
        }
        let d_standing = self.land.standing(i, new_k) - self.land.standing(i, old_k);
        self.t.w_vol * (after - before) - self.t.w_standing * (d_standing / self.t.standing_max)
    }

    #[inline]
    fn apply(&mut self, i: usize, old_k: usize, new_k: usize) {
        let nc = self.land.n_cycles;
        let (old_v, new_v) = (self.land.vols(i, old_k), self.land.vols(i, new_k));
        let s = self.land.stands[i];
        let (c0, o0) = (s.county as usize * nc, s.owner as usize * nc);
        for c in 0..nc {
            let dv = new_v[c] - old_v[c];
            if dv != 0.0 {
                self.county_v[c0 + c] += dv;
                self.owner_v[o0 + c] += dv;
            }
        }
        self.standing_total += self.land.standing(i, new_k) - self.land.standing(i, old_k);
    }
}

/// CPython's float `sum()`, which is Neumaier-compensated since 3.12.
fn py_sum(xs: &[f64]) -> f64 {
    let (mut s, mut c) = (0.0f64, 0.0f64);
    for &x in xs {
        let t = s + x;
        c += if s.abs() >= x.abs() { (s - t) + x } else { (x - t) + s };
        s = t;
    }
    if c != 0.0 && c.is_finite() { s + c } else { s }
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct Schedule {
    pub initial_temperature: f64, // NaN: calibrate
    pub initial_accept_rate: f64,
    pub cooling: f64,
    pub min_temperature: f64,
    pub frozen_accept_rate: f64,
    pub p_single: f64,
    pub iterations: i64, // per temperature level, already times the stand count
    pub stall_levels: i64,
    pub stall_when_frozen: i64,
    pub exact: i64,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct Outcome {
    pub objective: f64,
    pub initial_temperature: f64,
    pub seconds: f64,
    pub levels: i64,
    pub proposed: i64,
    pub accepted: i64,
}

/// The best plan, kept as an undo log from the current one. Python copies the whole plan at
/// every improvement; the log costs one entry per accepted move and never exceeds one plan.
struct Best {
    snapshot: Vec<i64>,
    log: Vec<(u32, u32)>, // (stand, option before the move), newest last
    live: bool,           // the best plan is `choice` with `log` undone
}

impl Best {
    fn mark(&mut self) {
        self.log.clear();
        self.live = true;
    }
    #[inline]
    fn moved(&mut self, choice: &[i64], i: usize, before: usize) {
        if self.live {
            if self.log.len() >= choice.len() {
                // `choice` still holds the plan before this move.
                self.materialise(choice);
            } else {
                self.log.push((i as u32, before as u32));
            }
        }
    }
    fn materialise(&mut self, choice: &[i64]) {
        self.snapshot.copy_from_slice(choice);
        for &(i, k) in self.log.iter().rev() {
            self.snapshot[i as usize] = k as i64;
        }
        self.live = false;
    }
    fn into_plan(mut self, choice: &[i64]) -> Vec<i64> {
        if self.live {
            self.materialise(choice);
        }
        self.snapshot
    }
}

/// `EXACT` repeats the Python's rounding; without it the search is the same but for last bits.
pub fn anneal<const EXACT: bool>(land: &Land, t: &Terms, s: &Schedule, seed: u64, initial: &[i64]) -> (Outcome, Vec<i64>) {
    let clock = std::time::Instant::now();
    let mut rng = PyRandom::new(seed);
    let mut obj = Objective::new(land, t);
    let mut choice = initial.to_vec();
    obj.reset(&choice);
    let mut cur = obj.total();
    let mut best_value = cur;
    let mut best = Best { snapshot: choice.clone(), log: Vec::new(), live: true };
    let n_decision = land.decision.len() as u32;

    let mut t0 = s.initial_temperature;
    if t0.is_nan() {
        let mut worse = Vec::new();
        for _ in 0..4000 {
            let i = land.decision[rng.below(n_decision)] as usize;
            let k = choice[i] as usize;
            let nk = rng.below(land.stands[i].n_options);
            if nk != k {
                let d = obj.delta::<EXACT>(i, k, nk);
                if d > 0.0 {
                    worse.push(d);
                }
            }
        }
        t0 = if worse.is_empty() {
            1.0
        } else {
            -(py_sum(&worse) / worse.len() as f64) / s.initial_accept_rate.ln()
        };
    }

    let mut temp = t0;
    let (mut levels, mut stalls, mut accepted, mut proposed) = (0i64, 0i64, 0i64, 0i64);
    while temp > s.min_temperature && stalls < s.stall_levels {
        let mut improved = false;
        let level_accepted = accepted;
        for _ in 0..s.iterations {
            proposed += 1;
            if rng.random() < s.p_single {
                let i = land.decision[rng.below(n_decision)] as usize;
                let k = choice[i] as usize;
                let nk = rng.below(land.stands[i].n_options);
                if nk == k {
                    continue;
                }
                let d = obj.delta::<EXACT>(i, k, nk);
                if d <= 0.0 || rng.random() < (-d / temp).exp() {
                    obj.apply(i, k, nk);
                    best.moved(&choice, i, k);
                    choice[i] = nk as i64;
                    cur += d;
                    accepted += 1;
                }
            } else {
                let i = land.decision[rng.below(n_decision)] as usize;
                let j = land.decision[rng.below(n_decision)] as usize;
                if i == j {
                    continue;
                }
                let (ki, kj) = (choice[i] as usize, choice[j] as usize);
                let ni = land.option_with_code(i, land.code_of(j, kj));
                let nj = land.option_with_code(j, land.code_of(i, ki));
                let (Some(ni), Some(nj)) = (ni, nj) else { continue };
                if ni == ki && nj == kj {
                    continue;
                }
                let d1 = obj.delta::<EXACT>(i, ki, ni);
                obj.apply(i, ki, ni);
                let d = d1 + obj.delta::<EXACT>(j, kj, nj);
                if d <= 0.0 || rng.random() < (-d / temp).exp() {
                    obj.apply(j, kj, nj);
                    best.moved(&choice, i, ki);
                    choice[i] = ni as i64;
                    best.moved(&choice, j, kj);
                    choice[j] = nj as i64;
                    cur += d;
                    accepted += 1;
                } else {
                    obj.apply(i, ni, ki);
                }
            }
            if cur < best_value - 1e-12 {
                best_value = cur;
                best.mark();
                improved = true;
            }
        }
        levels += 1;
        let rate = (accepted - level_accepted) as f64 / s.iterations as f64;
        if improved {
            stalls = 0;
        } else if s.stall_when_frozen == 0 || rate < s.frozen_accept_rate {
            stalls += 1;
        }
        temp *= s.cooling;
        obj.reset(&choice);
        cur = obj.total();
    }
    let plan = best.into_plan(&choice);
    let outcome = Outcome {
        objective: best_value,
        initial_temperature: t0,
        seconds: clock.elapsed().as_secs_f64(),
        levels,
        proposed,
        accepted,
    };
    (outcome, plan)
}

/// One restart per seed over `workers` threads that share the landscape.
pub fn search(land: &Land, t: &Terms, s: &Schedule, seeds: &[u64], initial: &[i64], workers: usize,
              outcomes: &mut [Outcome], plans: &mut [i64]) {
    let next = AtomicUsize::new(0);
    let slots = Mutex::new((outcomes, plans));
    std::thread::scope(|scope| {
        for _ in 0..workers.clamp(1, seeds.len()) {
            scope.spawn(|| loop {
                let r = next.fetch_add(1, Ordering::Relaxed);
                if r >= seeds.len() {
                    break;
                }
                let run = if s.exact != 0 { anneal::<true> } else { anneal::<false> };
                let (outcome, plan) = run(land, t, s, seeds[r], initial);
                let mut slot = slots.lock().unwrap();
                slot.0[r] = outcome;
                slot.1[r * initial.len()..(r + 1) * initial.len()].copy_from_slice(&plan);
            });
        }
    });
}
