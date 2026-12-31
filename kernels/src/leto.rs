//! `pipeline/leto_ca.py::segment`, from the standardised features on.
//!
//! Labels and their numbering match the NumPy/SciPy code.

/// `np.argsort` of `n` counts. NumPy leaves the order of ties unspecified, so it is asked for it.
pub type Order = extern "C" fn(n: usize, counts: *const i64, order: *mut i64);

pub struct Grid<'a> {
    pub rows: usize,
    pub cols: usize,
    pub valid: &'a [u8],
    pub forest: Vec<u16>, // rank of the cell's forest type among the grid's sorted types
    pub n_forest: usize,
    pub owner: &'a [i16],
    pub features: Vec<f32>, // standardised, [cell * n_features + feature]
    pub n_features: usize,
    pub weights: &'a [f64],
    pub forest_weight: f64,
    pub similarity: &'a [f64],
}

impl<'a> Grid<'a> {
    /// `features` is `[feature][cell]`; `forest` is 0 off the valid cells.
    pub fn new(rows: usize, cols: usize, valid: &'a [u8], forest: &[i32], owner: &'a [i16],
               features: &[f32], weights: &'a [f64], forest_weight: f64, similarity: &'a [f64]) -> Self {
        let (size, n_features) = (rows * cols, weights.len());
        let types: std::collections::BTreeSet<i32> = forest.iter().copied().collect();
        let rank: std::collections::HashMap<i32, u16> =
            types.iter().enumerate().map(|(i, &t)| (t, i as u16)).collect();
        let mut interleaved = vec![0.0; size * n_features];
        for (f, band) in features.chunks_exact(size).enumerate() {
            for (p, &x) in band.iter().enumerate() {
                interleaved[p * n_features + f] = x;
            }
        }
        Grid {
            rows, cols, valid, owner, weights, forest_weight, similarity, n_features,
            forest: forest.iter().map(|t| rank[t]).collect(),
            n_forest: types.len(),
            features: interleaved,
        }
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct Params {
    pub shared_edge_bonus: f64,
    pub convergence: f64,
    pub min_improvement: f64,
    pub max_similarity_difference: f64, // infinity: no gate
    pub block_side: i64,
    pub min_cells: i64,
    pub max_cells: i64,
    pub max_iterations: i64,
    pub eight_neighbors: i64,
    pub merge_similar: i64,
    pub similar_same_forest: i64,
    pub similar_min_edges: i64,
    pub similar_max_passes: i64,
    pub small_action: i64, // 0 retain, 1 force merge, 2 delete
}

fn root(parent: &mut [u32], mut x: u32) -> u32 {
    while parent[x as usize] != x {
        parent[x as usize] = parent[parent[x as usize] as usize];
        x = parent[x as usize];
    }
    x
}

/// 4-connected components of equal, positive labels, numbered by (old label, first cell).
fn split_disconnected(labels: &[i32], cols: usize) -> Vec<i32> {
    let mut parent: Vec<u32> = Vec::new();
    let mut old: Vec<i32> = Vec::new();
    let mut comp = vec![u32::MAX; labels.len()];
    for p in 0..labels.len() {
        let l = labels[p];
        if l <= 0 {
            continue;
        }
        let left = if p % cols > 0 && labels[p - 1] == l { comp[p - 1] } else { u32::MAX };
        let up = if p >= cols && labels[p - cols] == l { comp[p - cols] } else { u32::MAX };
        comp[p] = match (left != u32::MAX, up != u32::MAX) {
            (false, false) => {
                parent.push(parent.len() as u32);
                old.push(l);
                parent.len() as u32 - 1
            }
            (true, false) => left,
            (false, true) => up,
            (true, true) if left == up => left,
            (true, true) => {
                let (a, b) = (root(&mut parent, left), root(&mut parent, up));
                parent[a.max(b) as usize] = a.min(b); // the root stays the first cell's
                a.min(b)
            }
        };
    }
    let max_old = old.iter().copied().max().unwrap_or(0) as usize;
    let mut next = vec![0i32; max_old + 2];
    let roots: Vec<u32> = (0..parent.len() as u32).map(|c| root(&mut parent, c)).collect();
    for (c, &r) in roots.iter().enumerate() {
        if r as usize == c {
            next[old[c] as usize + 1] += 1;
        }
    }
    for i in 1..next.len() {
        next[i] += next[i - 1];
    }
    let mut id = vec![0i32; parent.len()];
    for (c, &r) in roots.iter().enumerate() {
        if r as usize == c {
            let n = &mut next[old[c] as usize];
            *n += 1;
            id[c] = *n;
        } else {
            id[c] = id[r as usize];
        }
    }
    comp.iter().map(|&c| if c == u32::MAX { 0 } else { id[c as usize] }).collect()
}

/// 4-connected components of a cell list in raster order, each in raster order, by first cell.
/// `member` is an all-false scratch grid and is left all false.
fn components(cells: &[u32], g: &Grid, member: &mut [bool]) -> Vec<Vec<u32>> {
    for &p in cells {
        member[p as usize] = true;
    }
    let mut out = Vec::new();
    for &p in cells {
        if !member[p as usize] {
            continue;
        }
        member[p as usize] = false;
        let mut comp = vec![p];
        let mut at = 0;
        while at < comp.len() {
            let q = comp[at] as usize;
            at += 1;
            let (r, c) = (q / g.cols, q % g.cols);
            let mut visit = |n: usize| {
                if member[n] {
                    member[n] = false;
                    comp.push(n as u32);
                }
            };
            if r > 0 { visit(q - g.cols) }
            if c > 0 { visit(q - 1) }
            if c + 1 < g.cols { visit(q + 1) }
            if r + 1 < g.rows { visit(q + g.cols) }
        }
        comp.sort_unstable();
        out.push(comp);
    }
    out
}

/// `create_initial_segments`: square blocks, split by owner, then by connectivity.
fn initial_segments(g: &Grid, side: usize) -> Vec<i32> {
    let mut labels = vec![0i32; g.valid.len()];
    let mut member = vec![false; g.valid.len()];
    let mut next = 1;
    for r0 in (0..g.rows).step_by(side) {
        for c0 in (0..g.cols).step_by(side) {
            let mut by_owner: std::collections::BTreeMap<i16, Vec<u32>> = Default::default();
            for r in r0..(r0 + side).min(g.rows) {
                for c in c0..(c0 + side).min(g.cols) {
                    let p = r * g.cols + c;
                    if g.valid[p] != 0 {
                        by_owner.entry(g.owner[p]).or_default().push(p as u32);
                    }
                }
            }
            for cells in by_owner.values() {
                for comp in components(cells, g, &mut member) {
                    for p in comp {
                        labels[p as usize] = next;
                    }
                    next += 1;
                }
            }
        }
    }
    labels
}

/// Per-segment dominant forest code and its count; ties go to the smallest code.
fn dominant_forest(labels: &[i32], g: &Grid, n: usize) -> (Vec<u16>, Vec<i64>) {
    let k = g.n_forest;
    let mut counts = vec![0u32; n * k];
    for (&l, &f) in labels.iter().zip(&g.forest) {
        if l > 0 {
            counts[l as usize * k + f as usize] += 1;
        }
    }
    counts
        .chunks_exact(k)
        .map(|row| {
            let mut b = 0;
            for i in 1..k {
                if row[i] > row[b] {
                    b = i;
                }
            }
            (b as u16, row[b] as i64)
        })
        .unzip()
}

/// Per-segment owner. No step ever joins cells of two owners, so any cell's owner is the mode.
fn segment_owner(labels: &[i32], g: &Grid, n: usize) -> Vec<i16> {
    let mut owner = vec![0; n];
    for (&l, &o) in labels.iter().zip(g.owner) {
        if l > 0 {
            owner[l as usize] = o;
        }
    }
    owner
}

struct Stats {
    n: usize,
    counts: Vec<i64>,
    means: Vec<f64>, // [segment * n_features + feature]
    forest: Vec<u16>,
    forest_count: Vec<i64>,
    owner: Vec<i16>,
}

fn segment_count(labels: &[i32]) -> usize {
    labels.iter().copied().max().unwrap_or(0) as usize + 1
}

fn cell_counts(labels: &[i32], n: usize) -> Vec<i64> {
    let mut counts = vec![0i64; n];
    for &l in labels {
        if l > 0 {
            counts[l as usize] += 1;
        }
    }
    counts
}

fn statistics(labels: &[i32], g: &Grid) -> Stats {
    let n = segment_count(labels);
    let nf = g.n_features;
    let counts = cell_counts(labels, n);
    let mut means = vec![0.0f64; n * nf];
    for (&l, x) in labels.iter().zip(g.features.chunks_exact(nf)) {
        if l > 0 {
            for (m, &v) in means[l as usize * nf..][..nf].iter_mut().zip(x) {
                *m += v as f64;
            }
        }
    }
    for s in 0..n {
        for f in 0..nf {
            means[s * nf + f] = if counts[s] > 0 { means[s * nf + f] / counts[s] as f64 } else { 0.0 };
        }
    }
    let (forest, forest_count) = dominant_forest(labels, g, n);
    let owner = segment_owner(labels, g, n);
    Stats { n, counts, means, forest, forest_count, owner }
}

/// `iterative_reassignment`: every boundary cell moves at once, scored on the last labels.
fn reassign(mut labels: Vec<i32>, g: &Grid, p: &Params) -> Vec<i32> {
    const FOUR: &[(isize, isize)] = &[(-1, 0), (0, -1), (0, 1), (1, 0)];
    const EIGHT: &[(isize, isize)] =
        &[(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)];
    let offsets = if p.eight_neighbors != 0 { EIGHT } else { FOUR };
    let nf = g.n_features;
    let total = g.valid.iter().filter(|&&v| v != 0).count();
    let mut moves: Vec<(usize, i32)> = Vec::new();
    for _ in 0..p.max_iterations {
        let st = statistics(&labels, g);
        moves.clear();
        let mut any_boundary = false;
        for r in 0..g.rows {
            for c in 0..g.cols {
                let q = r * g.cols + c;
                if g.valid[q] == 0 {
                    continue;
                }
                let current = labels[q];
                let differs = |n: usize| g.valid[n] != 0 && labels[n] != current;
                if !((r > 0 && differs(q - g.cols)) || (c > 0 && differs(q - 1))
                    || (c + 1 < g.cols && differs(q + 1)) || (r + 1 < g.rows && differs(q + g.cols)))
                {
                    continue;
                }
                any_boundary = true;
                let mut near = [0i32; 8];
                for (k, &(dr, dc)) in offsets.iter().enumerate() {
                    let (rr, cc) = (r as isize + dr, c as isize + dc);
                    if rr >= 0 && cc >= 0 && (rr as usize) < g.rows && (cc as usize) < g.cols {
                        near[k] = labels[rr as usize * g.cols + cc as usize];
                    }
                }
                let near = &near[..offsets.len()];
                let cost = |id: i32| {
                    let mut cost = 0.0;
                    for f in 0..nf {
                        let d = g.features[q * nf + f] as f64 - st.means[id as usize * nf + f];
                        cost += g.weights[f] * d * d;
                    }
                    cost += if st.forest[id as usize] == g.forest[q] { 0.0 } else { g.forest_weight };
                    cost - p.shared_edge_bonus * near.iter().filter(|&&x| x == id).count() as f64
                };
                let (mut best, mut best_cost) = (current, cost(current));
                for &cand in near {
                    if cand > 0 && cand != current && st.owner[cand as usize] == g.owner[q] {
                        let cc = cost(cand);
                        if cc < best_cost - p.min_improvement {
                            best_cost = cc;
                            best = cand;
                        }
                    }
                }
                if best != current {
                    moves.push((q, best));
                }
            }
        }
        if !any_boundary {
            break;
        }
        for &(q, id) in &moves {
            labels[q] = id;
        }
        if total == 0 || moves.len() as f64 / total as f64 <= p.convergence {
            break;
        }
    }
    labels
}

/// `split_oversized_segments`: bisect along the longer axis until each piece fits.
fn split_oversized(labels: &[i32], g: &Grid, max_cells: usize) -> Vec<i32> {
    let n = segment_count(labels);
    let mut cells: Vec<Vec<u32>> = vec![Vec::new(); n];
    for (p, &l) in labels.iter().enumerate() {
        if l > 0 {
            cells[l as usize].push(p as u32);
        }
    }
    let mut out = vec![0i32; labels.len()];
    let mut member = vec![false; labels.len()];
    let mut next = 1;
    for segment in cells.into_iter().filter(|c| !c.is_empty()) {
        let mut stack = vec![segment];
        while let Some(piece) = stack.pop() {
            if piece.len() <= max_cells || piece.len() <= 1 {
                for p in piece {
                    out[p as usize] = next;
                }
                next += 1;
                continue;
            }
            stack.extend(bisect(piece, g, &mut member));
        }
    }
    out
}

fn bisect(piece: Vec<u32>, g: &Grid, member: &mut [bool]) -> Vec<Vec<u32>> {
    let row = |p: u32| p as usize / g.cols;
    let col = |p: u32| p as usize % g.cols;
    // `int(np.median(...))`, relative to the segment's bounding box; the origin only matters
    // through the halved sum of the two middle values, which truncates the same either way.
    let split = |axis: &dyn Fn(u32) -> usize| {
        let mut v: Vec<usize> = piece.iter().map(|&p| axis(p)).collect();
        v.sort_unstable();
        let (lo, hi, m) = (v[0], v[v.len() - 1], v.len() / 2);
        let cut = if v.len() % 2 == 1 { v[m] } else { lo + (v[m - 1] - lo + v[m] - lo) / 2 };
        (hi - lo, cut)
    };
    let ((height, row_cut), (width, col_cut)) = (split(&row), split(&col));
    let (first, second): (Vec<u32>, Vec<u32>) = piece.iter().partition(|&&p| {
        if width >= height { col(p) <= col_cut } else { row(p) <= row_cut }
    });
    let mut pieces = Vec::new();
    for part in [first, second] {
        if !part.is_empty() {
            pieces.extend(components(&part, g, member));
        }
    }
    if pieces.len() < 2 {
        let half = piece.len() / 2;
        pieces = vec![piece[..half].to_vec(), piece[half..].to_vec()];
    }
    pieces
}

/// Adjacent segment pairs `(lo, hi, shared edges)`, sorted.
fn adjacency(labels: &[i32], cols: usize) -> Vec<(u32, u32, i64)> {
    let mut keys: Vec<u64> = Vec::new();
    let mut edge = |a: i32, b: i32| {
        if a > 0 && b > 0 && a != b {
            keys.push(((a.min(b) as u64) << 32) | a.max(b) as u64);
        }
    };
    for p in 0..labels.len() {
        if p % cols + 1 < cols {
            edge(labels[p], labels[p + 1]);
        }
        if p + cols < labels.len() {
            edge(labels[p], labels[p + cols]);
        }
    }
    keys.sort_unstable();
    let mut out: Vec<(u32, u32, i64)> = Vec::new();
    for k in keys {
        let (a, b) = ((k >> 32) as u32, k as u32);
        match out.last_mut() {
            Some(e) if e.0 == a && e.1 == b => e.2 += 1,
            _ => out.push((a, b, 1)),
        }
    }
    out
}

fn merge_small(mut labels: Vec<i32>, g: &Grid, p: &Params, max_cells: i64, order: Order) -> Vec<i32> {
    let nf = g.n_features;
    loop {
        let mut st = statistics(&labels, g);
        let small: Vec<u32> =
            (1..st.n as u32).filter(|&s| (1..p.min_cells).contains(&st.counts[s as usize])).collect();
        if small.is_empty() {
            return labels;
        }
        let sizes: Vec<i64> = small.iter().map(|&s| st.counts[s as usize]).collect();
        let mut visit = vec![0i64; small.len()];
        order(small.len(), sizes.as_ptr(), visit.as_mut_ptr());
        let pairs = adjacency(&labels, g.cols);
        let mut near: Vec<Vec<(u32, i64)>> = vec![Vec::new(); st.n];
        for &(a, b, shared) in &pairs {
            near[a as usize].push((b, shared));
            near[b as usize].push((a, shared));
        }
        let mut parent: Vec<u32> = (0..st.n as u32).collect();
        let mut size = st.counts.clone();
        let mut merged = 0;
        for &v in &visit {
            let s = small[v as usize];
            let src = s as usize;
            if root(&mut parent, s) != s || size[src] >= p.min_cells {
                continue;
            }
            let (mut best, mut best_cost) = (None, f64::INFINITY);
            for &(nb, shared) in &near[src] {
                let t = root(&mut parent, nb) as usize;
                if t == src || size[t] == 0 || st.owner[src] != st.owner[t]
                    || size[src] + size[t] > max_cells
                {
                    continue;
                }
                let mut cost = 0.0;
                for f in 0..nf {
                    let d = st.means[src * nf + f] - st.means[t * nf + f];
                    cost += g.weights[f] * d * d;
                }
                if st.forest[src] != st.forest[t] {
                    cost += g.forest_weight;
                }
                cost -= p.shared_edge_bonus * shared as f64;
                if cost < best_cost {
                    best_cost = cost;
                    best = Some(t);
                }
            }
            let Some(t) = best else { continue };
            let total = size[src] + size[t];
            for f in 0..nf {
                let combined = st.means[src * nf + f] * size[src] as f64
                    + st.means[t * nf + f] * size[t] as f64;
                st.means[t * nf + f] = combined / total as f64;
            }
            if st.forest[src] == st.forest[t] {
                st.forest_count[t] += st.forest_count[src];
            } else if st.forest_count[src] > st.forest_count[t] {
                st.forest[t] = st.forest[src];
                st.forest_count[t] = st.forest_count[src];
            }
            parent[src] = t as u32;
            size[t] = total;
            size[src] = 0;
            merged += 1;
        }
        if merged == 0 {
            return labels;
        }
        for l in labels.iter_mut().filter(|l| **l > 0) {
            *l = root(&mut parent, *l as u32) as i32;
        }
        labels = split_disconnected(&labels, g.cols);
    }
}

fn merge_similar(mut labels: Vec<i32>, g: &Grid, p: &Params) -> Vec<i32> {
    for _ in 0..p.similar_max_passes {
        let n = segment_count(&labels);
        let counts = cell_counts(&labels, n);
        let mut mean = vec![0.0f64; n];
        for (q, &l) in labels.iter().enumerate() {
            if l > 0 {
                mean[l as usize] += g.similarity[q];
            }
        }
        for (m, &c) in mean.iter_mut().zip(&counts) {
            *m = if c > 0 { *m / c as f64 } else { 0.0 };
        }
        let (forest, _) = dominant_forest(&labels, g, n);
        let owner = segment_owner(&labels, g, n);
        let mut cand: Vec<(f64, i64, usize, usize)> = Vec::new();
        for (a, b, shared) in adjacency(&labels, g.cols) {
            let (a, b) = (a as usize, b as usize);
            let gated = p.max_similarity_difference.is_finite();
            let diff = if gated { (mean[a] - mean[b]).abs() } else { 0.0 };
            if counts[a] + counts[b] <= p.max_cells
                && shared >= p.similar_min_edges
                && owner[a] == owner[b]
                && diff <= p.max_similarity_difference
                && (p.similar_same_forest == 0 || forest[a] == forest[b])
            {
                cand.push((diff, shared, a, b));
            }
        }
        cand.sort_by(|x, y| x.0.partial_cmp(&y.0).unwrap().then(y.1.cmp(&x.1)));
        let mut used = vec![false; n];
        let mut parent: Vec<i32> = (0..n as i32).collect();
        let mut merged = 0;
        for (_, _, a, b) in cand {
            if used[a] || used[b] {
                continue;
            }
            let (target, source) =
                if counts[a] > counts[b] || (counts[a] == counts[b] && a < b) { (a, b) } else { (b, a) };
            parent[source] = target as i32;
            used[a] = true;
            used[b] = true;
            merged += 1;
        }
        if merged == 0 {
            break;
        }
        for l in labels.iter_mut() {
            *l = parent[*l as usize];
        }
        labels = split_disconnected(&labels, g.cols);
    }
    labels
}

/// The labels, and how many segments `small_action` 2 deleted.
pub fn segment(g: &Grid, p: &Params, order: Order) -> (Vec<i32>, i64) {
    let mut deleted = 0;
    let labels = reassign(initial_segments(g, p.block_side as usize), g, p);
    let labels = split_disconnected(&labels, g.cols);
    let labels = split_disconnected(&split_oversized(&labels, g, p.max_cells as usize), g.cols);
    let mut labels = merge_small(labels, g, p, p.max_cells, order);
    if p.merge_similar != 0 {
        labels = merge_similar(labels, g, p);
    }
    match p.small_action {
        1 => labels = merge_small(labels, g, p, i64::MAX / 2, order),
        2 => {
            let counts = cell_counts(&labels, segment_count(&labels));
            deleted = counts.iter().filter(|&&c| c > 0 && c < p.min_cells).count() as i64;
            labels.iter_mut().filter(|l| counts[**l as usize] < p.min_cells).for_each(|l| *l = 0);
        }
        _ => {}
    }
    // Numbered 1..n without gaps already, so `renumber_segments` has nothing left to do.
    (split_disconnected(&labels, g.cols), deleted)
}
