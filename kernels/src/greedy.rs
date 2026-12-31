//! The fixed-point loop of `annealer.greedy_seed` over `harvest_scheduler.allocate_cycle`.

/// One harvest event of a stand's default trajectory.
pub struct Events<'a> {
    pub stand: &'a [i64],
    pub cycle: &'a [i64], // 0-based
    pub volume: &'a [f64],
    pub age: &'a [f64], // NaN sorts last, as in pandas
    pub county: &'a [i64],
    pub owner: &'a [i64],
}

/// Per-cycle budgets; TOTAL, COUNTY, OWNER as `greedy_seed` asks for them.
pub struct Budgets<'a> {
    pub total: f64,
    pub county: &'a [f64],
    pub owner: &'a [f64],
}

fn descending(a: f64, b: f64) -> std::cmp::Ordering {
    match (a.is_nan(), b.is_nan()) {
        (false, false) => b.partial_cmp(&a).unwrap(),
        (x, y) => x.cmp(&y),
    }
}

/// Marks in `fully` each stand whose every event was admitted. Returns the number of passes.
pub fn fixed_point(e: &Events, b: &Budgets, n_cycles: usize, fully: &mut [u8]) -> usize {
    // Priority never changes between passes, so sort once: cycle, oldest, largest, input order.
    let mut order: Vec<usize> = (0..e.stand.len()).collect();
    order.sort_by(|&x, &y| {
        e.cycle[x].cmp(&e.cycle[y])
            .then(descending(e.age[x], e.age[y]))
            .then(descending(e.volume[x], e.volume[y]))
    });
    let mut admitted = vec![0u32; fully.len()];
    let mut events = vec![0u32; fully.len()];
    let mut passes = 0;
    loop {
        passes += 1;
        admitted.fill(0);
        events.fill(0);
        let mut at = 0;
        for cycle in 0..n_cycles as i64 {
            let mut total = b.total;
            let mut county = b.county.to_vec();
            let mut owner = b.owner.to_vec();
            while at < order.len() && e.cycle[order[at]] == cycle {
                let x = order[at];
                at += 1;
                let (v, c, o) = (e.volume[x], e.county[x] as usize, e.owner[x] as usize);
                events[e.stand[x] as usize] += 1;
                if total < v || county[c] < v || owner[o] < v {
                    continue;
                }
                total -= v;
                county[c] -= v;
                owner[o] -= v;
                admitted[e.stand[x] as usize] += 1;
            }
        }
        let partial = |s: usize| admitted[s] > 0 && admitted[s] < events[s];
        let before = order.len();
        order.retain(|&x| !partial(e.stand[x] as usize));
        if order.len() == before || order.is_empty() {
            break;
        }
    }
    for (s, f) in fully.iter_mut().enumerate() {
        *f = (events[s] > 0 && admitted[s] == events[s]) as u8;
    }
    passes
}
